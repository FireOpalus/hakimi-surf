"""Regression tests for /admin identity, community, plugin bus, bili/memes, and songs fixes."""

from __future__ import annotations

import re
from pathlib import Path

from admin.build import _IdCollector, audit_html, build_html
from admin.build import main as build_main
from admin.csp import content_security_policy
from tests.js_runtime import find_js_engine, load_admin_dom_harness, run_js_harness

REPO_ROOT = Path(__file__).resolve().parent.parent
ADMIN_DIR = REPO_ROOT / "admin"


def _all_ids() -> list[str]:
    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)
    return sorted(set(collector.ids))


def _read_js(name: str) -> str:
    return (ADMIN_DIR / "src" / "js" / name).read_text(encoding="utf-8")


def test_media_community_html_build_audit_and_line_limits():
    """In-memory build passes all static audits, includes new DOM IDs, and keeps file budgets."""
    html = build_html()
    assert audit_html(html) == []

    collector = _IdCollector()
    collector.feed(html)
    id_set = set(collector.ids)
    for required_id in (
        "identity-persons-count",
        "mute-search",
        "mute-list-count",
        "song-search",
        "song-list-count",
        "song-list-pager",
        "song-storage-probe",
        "song-inbox-progress",
        "song-inbox-progress-text",
        "song-inbox-progress-bar",
        "song-inbox-cancel",
        "song-ref-voice-progress",
        "song-ref-voice-progress-text",
        "song-ref-voice-progress-bar",
        "song-ref-voice-cancel",
        "song-upload-progress",
        "song-upload-progress-text",
        "song-upload-progress-bar",
        "song-upload-cancel",
    ):
        assert required_id in id_set, f"Missing expected DOM id: {required_id}"

    for split_name in ("07a-bili-memes.js", "07b-songs-storage.js", "07c-songs-library.js"):
        src = _read_js(split_name)
        assert len(src.splitlines()) < 750, f"{split_name} exceeded 750 lines"
        stripped = src.strip()
        assert stripped.startswith("((App)=>{") and stripped.endswith("})(App);")


def test_identity_link_owner_guard_cross_person_and_card_drafts():
    """Verify A4 link/merge guards, A5 card draft preservation, and E6 identity pagination."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    comm_js = _read_js("06-identity-community.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'id-test-token';
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};

    const confirms = [];
    let nextConfirm = true;
    App.core.confirmDialog = async (msg, opts) => {{
      confirms.push({{ msg, opts }});
      return typeof nextConfirm === 'function' ? nextConfirm(msg, opts) : nextConfirm;
    }};
    const prompts = [];
    let nextPrompt = 'owner';
    App.core.promptDialog = async (title, opts) => {{
      prompts.push({{ title, opts }});
      return nextPrompt;
    }};

    const apiCalls = [];
    let failIdentity = false;
    App.core.api = async (path, method='GET', data, opts) => {{
      apiCalls.push({{ path, method, data, opts }});
      if (path === 'identity/persons' && failIdentity) throw Error('identity_unavailable');
      return {{ persons: latestPersons }};
    }};

    let latestPersons = [
      {{
        person_id: 'owner', display_name: 'BOISER', is_owner: true, muted: false,
        l2_tags: ['主人'],
        accounts: [
          {{ platform: 'onebot', user_id: '10001', nickname: 'B', source: 'owner_config' }}
        ]
      }},
      {{
        person_id: 'p_alice', display_name: 'Alice', is_owner: false, muted: false,
        l2_tags: ['猫派'],
        accounts: [{{ platform: 'telegram', user_id: '20002', nickname: 'ali', source: 'auto' }}]
      }},
      {{
        person_id: 'p_bob', display_name: 'Bob', is_owner: false, muted: false,
        l2_tags: [],
        accounts: [{{ platform: 'onebot', user_id: '30003', nickname: 'bob', source: 'auto' }}]
      }}
    ];

    {comm_js}

    (async () => {{
      App.views.renderIdentityCenter({{ persons: latestPersons }});

      // 1. Cross-person account move triggers danger confirm; cancel aborts API call
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      $('id-link-person').value = 'p_bob';
      $('id-link-platform').value = 'telegram';
      $('id-link-uid').value = '20002';
      $('id-link-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        confirms.length === 1 && confirms[0].opts.danger === true,
        'cross-person danger confirm required'
      );
      assert(
        confirms[0].msg.includes('Alice') && confirms[0].msg.includes('迁移'),
        'cross-person msg mismatch'
      );
      assert(apiCalls.length === 0, 'cancelled cross-person move must not call API');

      // 2. Link to owner requires danger confirm + exact prompt "owner"
      confirms.length = 0; prompts.length = 0; apiCalls.length = 0;
      nextConfirm = true; nextPrompt = 'wrong';
      $('id-link-person').value = 'owner';
      $('id-link-platform').value = 'discord';
      $('id-link-uid').value = '99999';
      $('id-link-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(confirms.length === 1 && confirms[0].opts.danger === true, 'owner confirm required');
      assert(confirms[0].msg.includes('Owner'), 'owner confirm copy must mention Owner');
      assert(prompts.length === 1, 'owner promptDialog required');
      assert(apiCalls.length === 0, 'wrong prompt input must block owner link');

      // Exact "owner" proceeds
      confirms.length = 0; prompts.length = 0; apiCalls.length = 0;
      nextPrompt = 'owner';
      $('id-link-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        apiCalls.length === 1 && apiCalls[0].path === 'identity/link',
        'exact owner must submit link'
      );

      // 3. Merge into owner highlights Owner danger warning
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      $('id-merge-source').value = 'p_bob';
      $('id-merge-target').value = 'owner';
      $('id-merge-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        confirms.length === 1
          && confirms[0].opts.danger === true
          && confirms[0].msg.includes('合并至 Owner'),
        'merge to owner must prominently warn about Owner privileges'
      );
      assert(apiCalls.length === 0, 'cancelled merge must not call API');

      // 4. Open <details> and unsaved card draft survive re-render of identity center
      const findAlice = () =>
        $('identity-persons-list').children.find(c => c.dataset.personId === 'p_alice');
      const aliceCard = findAlice();
      aliceCard.querySelector('details.card-edit-fold').open = true;
      aliceCard.querySelector('[data-role="display_name"]').value = 'Alice Draft Name';
      aliceCard.querySelector('[data-role="l2_tags"]').value = '未保存标签';
      App.views.renderIdentityCenter({{ persons: latestPersons }});
      const aliceAfter = findAlice();
      assert(
        aliceAfter.querySelector('details.card-edit-fold').open === true,
        'open fold must survive re-render'
      );
      assert(
        aliceAfter.querySelector('[data-role="display_name"]').value === 'Alice Draft Name',
        'unsaved display_name draft must survive re-render'
      );
      assert(
        aliceAfter.querySelector('[data-role="l2_tags"]').value === '未保存标签',
        'unsaved l2_tags draft must survive re-render'
      );

      // 5. Pagination: 65 persons -> initially 50 cards + load more button -> reveals 65
      const manyPersons = Array.from({{ length: 65 }}, (_, i) => ({{
        person_id: 'p_' + i, display_name: 'User ' + i, is_owner: false, muted: false, accounts: []
      }}));
      App.views.renderIdentityCenter({{ persons: manyPersons }});
      const cards1 = $('identity-persons-list').children.filter(c => c.tagName === 'ARTICLE');
      assert(cards1.length === 50, 'expected 50 identity cards on page 1, got ' + cards1.length);
      const loadMore = walk($('identity-persons-list')).find(
        n => n.tagName === 'BUTTON' && n.textContent.includes('加载更多')
      );
      assert(Boolean(loadMore), 'expected load more button for >50 identities');
      loadMore.dispatch('click');
      await Promise.all(pending.splice(0));
      const cards2 = $('identity-persons-list').children.filter(c => c.tagName === 'ARTICLE');
      assert(cards2.length === 65, 'expected 65 identity cards after load more');

      // 6. Fetch failure shows explicit error in panel
      failIdentity = true;
      let threw = false;
      try {{ await App.views.identityCenter(); }} catch {{ threw = true; }}
      assert(threw, 'identityCenter must rethrow on failure');
      assert(
        $('identity-persons-list').textContent.includes('加载失败'),
        'identity panel must display explicit load error'
      );

      emitOk('IDENTITY_FIXES_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Identity fixes JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "IDENTITY_FIXES_OK" in proc.stdout


def test_plugin_bus_confirmations_and_draft_preservation():
    """Verify A11 plugin bus danger confirmations and A5 card draft preservation."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    comm_js = _read_js("06-identity-community.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'pb-token';
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};

    const confirms = [];
    let nextConfirm = false;
    App.core.confirmDialog = async (msg, opts) => {{
      confirms.push({{ msg, opts }});
      return nextConfirm;
    }};
    const apiCalls = [];
    const pbPayload = {{
      ws_enabled: true, ws_path: '/ws/plugin',
      allowed_scopes_catalog: ['actions', 'sensors', 'chat', 'media'],
      plugins: [
        {{
          plugin_id: 'plug_a', display_name: 'Plug A', online: true, enabled: true,
          node_region: 'KR', scopes: ['actions', 'chat'], actions_count: 2
        }},
        {{
          plugin_id: 'plug_b', display_name: 'Plug B', online: true, enabled: true,
          node_region: 'CN', scopes: ['media'], actions_count: 1
        }}
      ]
    }};
    App.core.api = async (path, method='GET', data, opts) => {{
      apiCalls.push({{ path, method, data, opts }});
      return pbPayload;
    }};

    {comm_js}

    (async () => {{
      App.views.renderPluginBus(pbPayload);
      const findPlug = id => $('pb-plugins-list').children.find(c => c.dataset.pluginId === id);

      // 1. Disable credential requires danger confirm
      const cardA = findPlug('plug_a');
      const disableBtn = walk(cardA).find(
        n => n.tagName === 'BUTTON' && n.textContent === '禁用凭据'
      );
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      disableBtn.dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        confirms.length === 1 && confirms[0].opts.danger === true,
        'disable must ask danger confirm'
      );
      assert(apiCalls.length === 0, 'cancelled disable must not call API');

      // 2. Disconnect session requires danger confirm
      const discBtn = walk(cardA).find(n => n.tagName === 'BUTTON' && n.textContent === '断开会话');
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      discBtn.dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        confirms.length === 1 && confirms[0].opts.danger === true,
        'disconnect must ask danger confirm'
      );
      assert(apiCalls.length === 0, 'cancelled disconnect must not call API');

      // 3. Narrowing scope in card edit form requires danger confirm + preserves sibling draft
      const cardB = findPlug('plug_b');
      cardB.querySelector('details.card-edit-fold').open = true;
      cardB.querySelector('[data-role="display_name"]').value = 'Plug B Draft';

      const formA = cardA.querySelector('form.inline-edit-form');
      const chatCb = walk(cardA.querySelector('[data-role="scopes"]')).find(
        n => n.tagName === 'INPUT' && n.value === 'chat'
      );
      chatCb.checked = false;
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      formA.dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        confirms.length === 1
          && confirms[0].opts.danger === true
          && confirms[0].msg.includes('chat'),
        'narrowing scope must trigger danger confirm listing removed scope'
      );
      assert(apiCalls.length === 0, 'cancelled scope narrow must not PUT');

      confirms.length = 0; apiCalls.length = 0; nextConfirm = true;
      formA.dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        apiCalls.some(c => c.method === 'PUT' && c.path === 'plugins/plug_a'),
        'confirmed PUT missing'
      );
      const cardBAfter = findPlug('plug_b');
      assert(
        cardBAfter.querySelector('details.card-edit-fold').open === true,
        'other card open fold must persist'
      );
      assert(
        cardBAfter.querySelector('[data-role="display_name"]').value === 'Plug B Draft',
        'other card draft must persist after sibling save'
      );

      emitOk('PLUGIN_BUS_FIXES_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Plugin bus fixes JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "PLUGIN_BUS_FIXES_OK" in proc.stdout


def test_affection_split_dirty_protection_zero_confirm_and_moderation():
    """Verify A5 affection split, A11 zero/unmute/sign confirms, D8 fields, and E6 pagination."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    comm_js = _read_js("06-identity-community.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    {core_js}
    const {{ $, markDirty }} = App.core;
    App.core.token = 'comm-token';
    const dirtySet = new Set();
    App.core.isFormDirty = id => dirtySet.has(typeof id === 'string' ? id : id?.id);
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};

    const confirms = [];
    let nextConfirm = false;
    App.core.confirmDialog = async (msg, opts) => {{
      confirms.push({{ msg, opts }});
      return nextConfirm;
    }};
    let nextDiscard = false;
    let discardCalls = 0;
    App.core.confirmDiscardTabChanges = async () => {{
      discardCalls++;
      return nextDiscard;
    }};

    const apiCalls = [];
    const affUsers = Array.from({{ length: 60 }}, (_, i) => ({{
      user_id: String(10000 + i), platform: 'onebot', nickname: 'U' + i,
      score: i === 0 ? 5 : 50, level: 3, tier: 'normal', tier_label: '普通群友'
    }}));
    const affResp = () => ({{
      source: 'sqlite',
      config: {{
        enabled: true, initial_score: 50, daily_positive_cap: 8, farewell_message: '再见'
      }},
      users: affUsers
    }});
    const mutedMany = Array.from({{ length: 55 }}, (_, i) => ({{
      platform: i === 0 ? 'telegram' : 'onebot',
      user_id: String(20000 + i),
      nickname: 'Bad' + i,
      person_id: 'p_bad_' + i,
      source: i === 0 ? 'affection_zero' : 'manual',
      created: 1700001000 - i,
      delete_status: i === 0 ? 'not_supported' : 'not_requested'
    }}));
    const modResp = () => ({{
      muted_users: mutedMany.filter(x => x.platform === 'onebot'),
      platform_muted_users: mutedMany.filter(x => x.platform !== 'onebot'),
      proposals: [
        {{
          id: 'prop_exp', platform: 'onebot', user_id: '30001', nickname: 'Old',
          reason: '注入', created: 1700000000, expires: 1700086400, status: 'expired'
        }}
      ]
    }});
    App.core.api = async (path, method='GET', data, opts) => {{
      apiCalls.push({{ path, method, data, opts }});
      if (path === 'affection' || path === 'affection/users'
          || path.startsWith('affection/users/')) {{
        if (path.endsWith('/history')) return {{ items: [] }};
        return affResp();
      }}
      if (path === 'affection/history') return {{ items: [] }};
      if (path === 'moderation') return modResp();
      if (path === 'longnick') {{
        return {{ status: 'ok', source: 'env', config: {{ enabled: true, cooldown_hours: 12 }} }};
      }}
      return {{ status: 'ok' }};
    }};

    {comm_js}

    (async () => {{
      assert(typeof App.views.renderAffectionConfig === 'function', 'renderAffectionConfig');
      assert(typeof App.views.renderAffectionData === 'function', 'renderAffectionData');
      assert(App.views.proposalStatusLabels.expired === '已过期', 'expired label missing');

      // 1. Dirty aff-config-form is NOT overwritten by user actions or community sync
      App.views.renderAffection(affResp(), {{ force: true }});
      $('aff-initial-score').value = '77';
      dirtySet.add('aff-config-form');
      markDirty('aff-config-form');
      await App.actions.saveAffectionUser('10001', 'onebot', 60, 'U1', 'admin_plus_10');
      assert($('aff-initial-score').value === '77', 'saveAffectionUser overwrote dirty form');
      await App.actions.syncCommunityAndAffection();
      assert($('aff-initial-score').value === '77', 'syncCommunity overwrote dirty form');

      // 2. refresh-community checks unsaved changes first
      discardCalls = 0; apiCalls.length = 0; nextDiscard = false;
      $('refresh-community').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(discardCalls === 1 && apiCalls.length === 0, 'refresh-community must guard dirty');

      // 3. Setting 0 in aff-user-form requires danger confirm
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      $('aff-set-platform').value = 'onebot';
      $('aff-set-uid').value = '123456';
      $('aff-set-score').value = '0';
      $('aff-user-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(confirms.length === 1 && confirms[0].opts.danger === true, 'score=0 danger confirm');
      assert(apiCalls.length === 0, 'cancelled score=0 must not call API');

      // 4. Affection users pagination (50/page) and accurate search emptyText
      const rowsPage1 = walk($('aff-users-table')).filter(n => n.tagName === 'TR');
      assert(rowsPage1.length === 51, 'expected 1 header + 50 rows, got ' + rowsPage1.length);
      $('aff-search').value = 'NO_MATCH_XYZ';
      App.views.renderAffectionData(affResp());
      assert(
        $('aff-users-table').textContent.includes('没有匹配「no_match_xyz」'),
        'affection search emptyText mismatch'
      );
      $('aff-search').value = '';

      // 5. Moderation: mute-list displays source & person_id, paginates, searches, confirms unmute
      await App.views.community();
      const muteTxt = $('mute-list').textContent;
      assert(
        muteTxt.includes('好感归零') && muteTxt.includes('p_bad_0'),
        'mute-list must show source and person_id'
      );
      const muteRows1 = walk($('mute-list')).filter(n => n.tagName === 'TR');
      assert(muteRows1.length === 51, 'expected 50 mute rows on page 1');
      $('mute-search').value = 'p_bad_0';
      App.views.renderMuteList();
      const muteRowsFiltered = walk($('mute-list')).filter(n => n.tagName === 'TR');
      assert(muteRowsFiltered.length === 2, 'mute-search must filter to 1 matching row');
      const unmuteBtn = walk($('mute-list')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '解除屏蔽'
      );
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      unmuteBtn.dispatch('click');
      await Promise.all(pending.splice(0));
      assert(confirms.length === 1 && confirms[0].opts.danger === true, 'unmute danger confirm');
      assert(apiCalls.length === 0, 'cancelled unmute must not DELETE');

      // 6. Proposals table shows expired label and created/expires time
      const propTxt = $('mute-proposals').textContent;
      assert(
        propTxt.includes('已过期') && propTxt.includes('创建：') && propTxt.includes('过期：'),
        'proposals must display expired label and created/expires times'
      );

      // 7. Immediate longnick publish requires danger confirm
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      $('sign-text').value = '今日心情不错';
      $('sign-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(confirms.length === 1 && confirms[0].opts.danger === true, 'sign danger confirm');
      assert(apiCalls.length === 0, 'cancelled sign publish must not POST');

      emitOk('COMMUNITY_AFFECTION_FIXES_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Community JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "COMMUNITY_AFFECTION_FIXES_OK" in proc.stdout


def test_bili_qr_hardening_and_memes_batch_upload():
    """Verify E3 Bili QR pause/retry/error surfacing and meme error labels, limits, and batch."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    bili_js = _read_js("07a-bili-memes.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    MockNode.prototype.appendChild = function(n) {{ this.append(n); return n; }};
    const docListeners = {{}};
    document.addEventListener = (evt, fn) => {{ (docListeners[evt] ||= []).push(fn); }};
    const timers = domHarness.recordTimeouts();
    globalThis.URL = {{ createObjectURL: () => 'blob:meme-1', revokeObjectURL: () => {{}} }};

    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'bili-meme-token';
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};
    const notices = [];
    App.core.notice = (msg, err=false) => notices.push({{ msg, err }});

    let qrPollMode = 'fail';
    let qrPollCount = 0;
    let failBiliAccount = false;
    let memesRefreshed = 0;
    App.core.api = async (path, method='GET', data) => {{
      if (path === 'bili-account/qr-start') return {{ qrcode_key: 'qr_key_1', qr_modules: ['1'] }};
      if (path === 'bili-account/qr-poll') {{
        qrPollCount++;
        if (qrPollMode === 'fail') throw Error('transient_net_error');
        if (qrPollMode === 'confirmed') {{
          return {{ status: 'confirmed', account_mask: '12***89', has_refresh_token: true }};
        }}
        return {{ status: 'waiting' }};
      }}
      if (path === 'bili-account') {{
        if (failBiliAccount) throw Error('bili_status_boom');
        return {{
          config: {{
            enabled: false, allow_like: false, allow_favorite: false,
            favorite_folder_id: '', daily_action_limit: 1
          }},
          watch_history_counts: {{
            done: 0, processing: 0, retryable: 0, exhausted: 0, uncertain: 0
          }},
          credentials: {{ sessdata: true }}, recent_runs: [], source: 'env',
          credential_source: 'sqlite', timezone: 'Asia/Shanghai', actions_today: 0
        }};
      }}
      if (path === 'bili-account/video-watch') {{
        return {{
          config: {{ enabled: false, max_seconds: 180, daily_limit: 3 }},
          source: 'env', attempts_today: 0, remaining_today: 3, recent_attempts: []
        }};
      }}
      if (path === 'memes' && method === 'GET') {{
        memesRefreshed++;
        return {{
          items: [{{ id: 'm1', label: '开心', width: 100, height: 100, byte_size: 1048576 }}],
          max_memes: 3,
          max_library_bytes: 5 * 1048576,
          max_upload_bytes: 2 * 1048576,
          loaded_prompt_count: 1
        }};
      }}
      return {{}};
    }};

    {bili_js}

    (async () => {{
      // 1. Bili QR pauses when document.hidden === true and resumes on visibilitychange
      $('bili-qr-start').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(timers.length === 1, 'initial QR timer scheduled');
      document.hidden = true;
      timers[0].fn();
      await flush();
      assert(qrPollCount === 0, 'hidden document must pause QR polling without calling API');
      assert($('bili-qr-status').textContent.includes('暂停'), 'paused QR status text missing');

      // Resume on visibilitychange -> transient errors retry 3 times with backoff, stop on 4th
      document.hidden = false;
      for (const fn of docListeners['visibilitychange'] || []) fn();
      await flush();
      assert(qrPollCount === 1, 'visibilitychange must resume QR polling');
      assert(timers.length === 2 && timers[1].ms === 2000, 'retry 1 delay must be 2000ms');
      timers[1].fn(); await flush();
      assert(qrPollCount === 2 && timers[2].ms === 4000, 'retry 2 delay must be 4000ms');
      timers[2].fn(); await flush();
      assert(qrPollCount === 3 && timers[3].ms === 8000, 'retry 3 delay must be 8000ms');
      timers[3].fn(); await flush();
      assert(qrPollCount === 4, '4th failure should terminate polling');
      assert($('bili-qr-status').textContent.includes('连续失败 3 次'), 'terminal failure status');

      // 2. QR confirmed -> biliAccount() failure is surfaced via error notice (not swallowed)
      qrPollMode = 'confirmed'; failBiliAccount = true; notices.length = 0; timers.length = 0;
      $('bili-qr-start').dispatch('click');
      await Promise.all(pending.splice(0));
      timers[0].fn();
      await flush(30);
      assert(
        notices.some(
          n => n.err === true
            && n.msg.includes('刷新账号状态失败')
            && n.msg.includes('bili_status_boom')
        ),
        'biliAccount refresh error after QR confirm must surface via error notice'
      );

      // 3. Memes error labels & dynamic limits from API
      assert(App.views.memeErrorLabels.meme_library_full.includes('上限'), 'memeErrorLabels');
      assert(App.actions.mapMemeError({{ message: 'HTTP 413' }}).includes('413'), 'meme HTTP 413');
      await App.views.memes();
      assert(
        $('meme-state').textContent.includes('1 / 3 张')
          && $('meme-state').textContent.includes('/ 5 MiB'),
        'memes must render limits from API response'
      );

      // 4. Batch upload pre-checks count limit (>3 total) before uploading
      notices.length = 0;
      App.actions.queueMemeFiles([
        {{ name: 'a.png', size: 100000 }},
        {{ name: 'b.png', size: 100000 }},
        {{ name: 'c.png', size: 100000 }}
      ]);
      $('meme-upload').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        notices.some(n => n.err === true && n.msg.includes('超出表情库上限')),
        'count pre-check must reject exceeding max_memes'
      );
      App.actions.clearMemeQueue();

      // 5. Batch upload partial failure -> try/finally refreshes list & reports 成功 1 / 失败 1
      let upIdx = 0;
      App.actions.memeRequest = async () => {{
        upIdx++;
        if (upIdx === 2) throw Error('meme_image_format');
        return {{ json: async () => ({{ first_frame_only: false }}) }};
      }};
      memesRefreshed = 0; notices.length = 0;
      App.actions.queueMemeFiles([
        {{ name: 'good.png', size: 100000 }},
        {{ name: 'bad.png', size: 100000 }}
      ]);
      $('meme-upload').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(memesRefreshed === 1, 'try/finally must refresh memes() even on partial failure');
      assert(
        notices.some(n => n.err === true && n.msg.includes('成功 1 / 失败 1')),
        'batch summary notice mismatch'
      );

      emitOk('BILI_MEMES_FIXES_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Bili/memes JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "BILI_MEMES_FIXES_OK" in proc.stdout


def test_songs_refresh_bypass_xhr_upload_progress_cancel_and_mime_sanitize():
    """Verify D1 refresh bypass, A11 storage confirm, E4/D6 XHR upload/cancel/MIME, D7/D8."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    storage_js = _read_js("07b-songs-storage.js")
    lib_js = _read_js("07c-songs-library.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    const xhrInstances = [];
    class FakeXHR {{
      constructor() {{
        this.headers = {{}};
        this.upload = {{}};
        this.status = 0;
        this.responseText = '';
        this.aborted = false;
        xhrInstances.push(this);
      }}
      open(method, url, async) {{ this.method = method; this.url = url; this.async = async; }}
      setRequestHeader(k, v) {{ this.headers[k] = v; }}
      send(body) {{ this.body = body; }}
      abort() {{
        this.aborted = true;
        if (typeof this.onabort === 'function') this.onabort();
      }}
      emitProgress(loaded, total) {{
        if (typeof this.upload.onprogress === 'function') {{
          this.upload.onprogress({{ loaded, total }});
        }}
      }}
      emitLoad(status, jsonObj) {{
        this.status = status;
        this.responseText = JSON.stringify(jsonObj);
        if (typeof this.onload === 'function') this.onload();
      }}
    }}
    globalThis.XMLHttpRequest = FakeXHR;

    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'song-xhr-token';
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};
    const notices = [];
    App.core.notice = (msg, err=false) => notices.push({{ msg, err }});
    const confirms = [];
    let nextConfirm = false;
    App.core.confirmDialog = async (msg, opts) => {{
      confirms.push({{ msg, opts }});
      return nextConfirm;
    }};

    const apiCalls = [];
    App.core.api = async (path, method='GET', data, opts) => {{
      apiCalls.push({{ path, method, data, opts }});
      if (path === 'songs') {{
        return {{
          items: [], max_songs: 150, max_library_bytes: 200 * 1048576,
          max_upload_bytes: 50 * 1048576, max_duration_seconds: 45,
          available_engines: ['dual', 'seed_vc'], default_engine: 'dual',
          drive_configured: true, colab_configured: true, loaded_prompt_count: 0, total_bytes: 0
        }};
      }}
      if (path === 'songs/storage' || path === 'songs/storage/refresh') {{
        return {{
          configured: true, source: 'sqlite',
          drive_songs_folder_id: 'f_root', folders: {{ root: 'f_root' }}
        }};
      }}
      if (path === 'songs/inbox' || path === 'songs/inbox/refresh') return {{ items: [] }};
      if (path === 'songs/voices' || path === 'songs/voices/refresh') {{
        return {{ ref_voices: [], rvc_models: [] }};
      }}
      return {{}};
    }};

    {storage_js}
    {lib_js}

    (async () => {{
      // 1. D7 error labels completeness
      for (const code of [
        'song_upload_timeout', 'song_ref_voice_upload_timeout', 'invalid_song_clip',
        'invalid_content_length', 'song_drive_file_too_large', 'song_drive_file_outside_scope',
        'song_audio_unavailable', 'song_not_found', 'colab_worker_timeout', 'HTTP 413'
      ]) {{
        assert(Boolean(App.views.songErrorLabels[code]), 'missing songErrorLabels.' + code);
      }}

      // 2. D1: Initial page load uses GET; manual refresh buttons call POST .../refresh
      apiCalls.length = 0;
      await App.views.songs();
      await flush();
      assert(apiCalls.some(c => c.path === 'songs/storage' && c.method === 'GET'), 'init GET');
      assert(apiCalls.some(c => c.path === 'songs/inbox' && c.method === 'GET'), 'inbox GET');
      assert(apiCalls.some(c => c.path === 'songs/voices' && c.method === 'GET'), 'voices GET');

      assert(
        $('song-state').textContent.includes('0 / 150 首')
          && $('song-state').textContent.includes('/ 200 MiB'),
        'dynamic song limits mismatch'
      );
      assert($('song-learn-engine').options.length === 2, 'available_engines select mismatch');

      apiCalls.length = 0;
      $('song-refresh-inbox').dispatch('click');
      $('song-learn-refresh-voices').dispatch('click');
      $('song-storage-probe').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        apiCalls.some(c => c.path === 'songs/inbox/refresh' && c.method === 'POST'),
        'inbox refresh must POST'
      );
      assert(
        apiCalls.some(c => c.path === 'songs/voices/refresh' && c.method === 'POST'),
        'voices refresh must POST'
      );
      assert(
        apiCalls.some(c => c.path === 'songs/storage/refresh' && c.method === 'POST'),
        'storage probe must POST'
      );

      // 3. A11: Modifying Drive folder root requires danger confirm
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      $('song-drive-folder-id').value = 'new_root_999';
      $('song-storage-form').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(
        confirms.length === 1 && confirms[0].opts.danger === true,
        'storage root change must ask danger confirm'
      );
      assert(
        !apiCalls.some(c => c.path === 'songs/storage' && c.method === 'PUT'),
        'cancelled storage change must not PUT'
      );

      // 4. E4 & D6: /upload uses XHR, normalizes audio/x-flac, sanitizes "..", shows progress
      xhrInstances.length = 0;
      const flacFile = {{ name: 'my..song..test.flac', type: 'audio/x-flac', size: 2097152 }};
      App.actions.setSelectedSongFile(flacFile);
      $('song-title').value = '测试翻唱';
      $('song-start').value = '0';
      $('song-duration').value = '30';
      $('song-upload').dispatch('submit');
      await flush();
      assert(xhrInstances.length === 1, 'upload must create XMLHttpRequest');
      const xhr1 = xhrInstances[0];
      assert(
        xhr1.url === '/admin/api/songs/upload' && !xhr1.url.includes('?'),
        'XHR must use same-origin path without query'
      );
      assert(xhr1.headers['Authorization'] === 'Bearer song-xhr-token', 'XHR Bearer header');
      assert(
        xhr1.headers['Content-Type'] === 'application/octet-stream',
        'audio/x-flac must normalize to application/octet-stream'
      );
      assert(
        !decodeURIComponent(xhr1.headers['X-Song-Filename']).includes('..'),
        'filename ".." must be sanitized'
      );
      assert($('song-file').disabled === true, 'file input must be disabled while uploading');
      assert($('song-upload-progress').hidden === false, 'progress container must be visible');
      xhr1.emitProgress(1048576, 2097152);
      assert($('song-upload-progress-bar').value === 50, 'progress bar must show 50%');
      assert($('song-upload-progress-text').textContent.includes('50%'), 'progress text %');
      xhr1.emitLoad(200, {{ id: 'new_s1' }});
      await Promise.all(pending.splice(0));
      assert(
        $('song-file').disabled === false && $('song-upload-progress').hidden === true,
        'UI must reset after upload'
      );

      // 5. E4: Inbox upload cancel button aborts XHR cleanly
      xhrInstances.length = 0; notices.length = 0;
      $('song-inbox-file').files = [{{ name: 'track..1.mp3', type: 'audio/mpeg', size: 4194304 }}];
      $('song-inbox-upload').dispatch('click');
      await flush();
      assert(xhrInstances.length === 1, 'inbox upload must create XHR');
      assert(
        !decodeURIComponent(xhrInstances[0].headers['X-Drive-Filename']).includes('..'),
        'inbox filename ".." must be sanitized'
      );
      assert($('song-inbox-file').disabled === true, 'inbox file input disabled while uploading');
      $('song-inbox-cancel').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(xhrInstances[0].aborted === true, 'cancel button must call xhr.abort()');
      assert(
        $('song-inbox-file').disabled === false && $('song-inbox-progress').hidden === true,
        'inbox UI reset after cancel'
      );
      assert(notices.some(n => n.err === false && n.msg.includes('已取消上传')), 'cancel notice');

      emitOk('SONGS_XHR_REFRESH_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Songs XHR/refresh JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "SONGS_XHR_REFRESH_OK" in proc.stdout


def test_songs_blob_lru_playback_exclusivity_tab_leave_search_and_pagination():
    """Verify E5 blob LRU(12)/active_take/single-player/tab-leave and E6/13 search/pager."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    storage_js = _read_js("07b-songs-storage.js")
    lib_js = _read_js("07c-songs-library.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    const revoked = [];
    let blobSeq = 0;
    globalThis.URL = {{
      createObjectURL: () => 'blob:song-' + (++blobSeq),
      revokeObjectURL: (u) => revoked.push(u)
    }};

    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'song-play-token';
    App.core.tab = 'songs';
    App.actions.selectTab = (key) => {{ App.core.tab = key; }};
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};

    let resolveSearch = null;
    App.core.api = (path, method='GET', data) => {{
      if (path === 'songs/search-sources') {{
        return new Promise((resolve) => {{ resolveSearch = resolve; }});
      }}
      return Promise.resolve({{ items: [] }});
    }};

    {storage_js}
    {lib_js}

    (async () => {{
      await flush();

      // 1. E5: LRU cache max 12 revokes oldest URLs and updates recency on get
      for (let i = 1; i <= 12; i++) {{
        App.actions.putCachedSongBlob('k' + i + ':active:t1', 'blob:u' + i);
      }}
      assert(App.actions.getCachedSongBlob('k1:active:t1') === 'blob:u1', 'LRU hit failed');
      App.actions.putCachedSongBlob('k13:active:t1', 'blob:u13');
      assert(App.views.songsState.blobCache.size === 12, 'LRU cache must cap at 12');
      assert(
        revoked.includes('blob:u2') && !revoked.includes('blob:u1'),
        'LRU must evict k2 not touched k1'
      );
      App.views.songsState.blobCache.clear();
      revoked.length = 0;

      // 2. E5: Cache key includes active_take; single-player mutual exclusion; created shown
      App.actions.songRequest = async () => ({{ blob: async () => ({{}}) }});
      const s1TakeA = {{
        id: 's1', title: '曲目一', artist: 'A', duration_ms: 40000, byte_size: 400000,
        created: 1700000000, active_take: 'yingmusic_svc', active_engine: 'yingmusic_svc'
      }};
      const s2 = {{
        id: 's2', title: '曲目二', artist: 'B', duration_ms: 42000, byte_size: 410000,
        created: 1700000100, active_take: 'seed_vc', active_engine: 'seed_vc'
      }};
      App.views.renderSongList([s1TakeA, s2], App.views.songGeneration);
      assert($('song-list').textContent.includes('入库 '), 'song card must display created time');

      const playBtns = walk($('song-list')).filter(
        n => n.tagName === 'BUTTON' && n.textContent === '试听'
      );
      assert(playBtns.length === 2, 'expected 2 play buttons');
      playBtns[0].dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        App.views.songsState.blobCache.has('s1:active:yingmusic_svc'),
        'cache key must include active_take'
      );
      const audio1 = walk($('song-list')).find(n => n.tagName === 'AUDIO');
      let audio1Paused = false;
      audio1.pause = () => {{ audio1Paused = true; }};
      audio1.dispatch('play');

      // Playing second song pauses first song
      playBtns[1].dispatch('click');
      await Promise.all(pending.splice(0));
      assert(audio1Paused === true, 'playing second song must pause first song');

      // Switching active_take on s1 does NOT reuse old yingmusic_svc blob
      const s1TakeB = {{ ...s1TakeA, active_take: 'seed_vc', active_engine: 'seed_vc' }};
      App.views.renderSongList([s1TakeB], App.views.songGeneration);
      const newPlayBtns = walk($('song-list')).filter(
        n => n.tagName === 'BUTTON' && n.textContent === '试听'
      );
      assert(newPlayBtns.length === 1, 'changed active_take must miss old cache');

      // 3. E5: Leaving #songs tab pauses active audio and revokes all blobs
      newPlayBtns[0].dispatch('click');
      await Promise.all(pending.splice(0));
      const activeAudio = App.views.songsState.activeAudio;
      let leftPaused = false;
      activeAudio.pause = () => {{ leftPaused = true; }};
      revoked.length = 0;
      App.actions.selectTab('overview');
      assert(leftPaused === true, 'leaving #songs tab must pause active audio');
      assert(
        App.views.songsState.blobCache.size === 0 && revoked.length > 0,
        'leaving #songs must revoke blobCache'
      );

      // 4. E6 & 13: Pagination (50/page) + search + inbox emptyText + song-finder loading
      const manySongs = Array.from({{ length: 62 }}, (_, i) => ({{
        id: 'id_' + i, title: 'Song ' + i, artist: 'Art' + i,
        duration_ms: 30000, byte_size: 300000, created: 1700000000 + i
      }}));
      App.views.renderSongList(manySongs, App.views.songGeneration);
      assert($('song-list').children.length === 50, 'song-list page 1 must render 50 cards');
      assert($('song-list-pager').hidden === false, 'pager must be visible when >50 songs');
      const moreSongsBtn = walk($('song-list-pager')).find(n => n.tagName === 'BUTTON');
      moreSongsBtn.dispatch('click');
      await Promise.all(pending.splice(0));
      assert($('song-list').children.length === 62, 'load more must reveal all 62 songs');

      $('song-search').value = 'Song 61';
      App.views.renderSongList(manySongs, App.views.songGeneration);
      assert(
        $('song-list').children.length === 1 && $('song-list').textContent.includes('Song 61'),
        'song-search must filter'
      );
      $('song-search').value = '';

      App.views.renderSongInboxTable([], '');
      assert(
        $('song-inbox-table').textContent.includes('Drive inbox 暂无待学原曲'),
        'inbox emptyText mismatch'
      );

      $('song-finder-query').value = '晴天';
      $('song-finder-form').dispatch('submit');
      await flush();
      assert(
        $('song-finder-results').textContent.includes('检索中'),
        'song-finder must show loading placeholder while searching'
      );
      resolveSearch({{ provider_used: 'bilibili_public', candidates: [] }});
      await Promise.all(pending.splice(0));

      emitOk('SONGS_PLAYBACK_PAGINATION_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Songs playback JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "SONGS_PLAYBACK_PAGINATION_OK" in proc.stdout


def test_bili_full_suite_dom_csp_and_build_invariants():
    """Verify Full Bilibili Suite DOM controls, CSP, zero query-token URLs, and arch sync."""
    assert build_main(["--check", "--verify-file"]) == 0
    html = (ADMIN_DIR / "admin_page.html").read_text(encoding="utf-8")
    assert audit_html(html) == []
    csp = content_security_policy(html)
    assert "script-src 'sha256-" in csp
    assert "style-src 'sha256-" in csp
    assert "img-src blob:" in csp
    assert "form-action 'none'" in csp

    collector = _IdCollector()
    collector.feed(html)
    id_set = set(collector.ids)
    assert len(collector.ids) == len(id_set), "Duplicate DOM IDs found"

    required_bili_ids = (
        "bili-summary-pills",
        "bili-danmaku",
        "bili-sub-replies",
        "bili-search",
        "bili-rich-dynamics",
        "bili-coin-balance",
        "bili-allow-coin",
        "bili-daily-coin-limit",
        "bili-coin-multiply",
        "bili-min-coin-reserve",
        "bili-allow-follow",
        "bili-daily-follow-limit",
        "bili-max-auto-follow",
        "bili-owner-uid",
        "bili-owner-dm-watch",
        "bili-owner-dm-reply",
        "bili-inbox-digest",
        "bili-owner-dm-hint",
        "bili-check-inbox",
        "bili-inbox-result",
        "bili-allow-draft",
        "bili-daily-draft-limit",
        "video-watch-nas-badge",
        "video-watch-prefer-nas",
        "video-watch-long-audio",
        "video-watch-audio-seconds",
        "bili-follows-summary",
        "bili-follows-refresh",
        "bili-follows-table",
        "bili-drafts-summary",
        "bili-draft-filter",
        "bili-drafts-refresh",
        "bili-draft-compose",
        "bili-draft-text",
        "bili-draft-topic",
        "bili-draft-images",
        "bili-draft-picked",
        "bili-draft-create",
        "bili-draft-clear",
        "bili-drafts-list",
    )
    for elem_id in required_bili_ids:
        assert elem_id in id_set, f"Missing Bilibili Full-Suite DOM id: {elem_id}"

    media_html = (ADMIN_DIR / "src" / "views" / "media.html").read_text(encoding="utf-8")
    bili_js = _read_js("07a-bili-memes.js")
    assert not re.search(r"\son[a-z]+\s*=", media_html, re.I)
    assert not re.search(r"\son[a-z]+\s*=", bili_js, re.I)
    assert not re.search(r"\sstyle\s*=", media_html, re.I)
    assert "?token=" not in bili_js
    assert not re.search(r"drafts/[^'\"]*\?", bili_js)
    assert "URL.createObjectURL(" in bili_js
    assert "URL.revokeObjectURL(" in bili_js

    arch = (REPO_ROOT / "architecture.html").read_text(encoding="utf-8")
    for token in (
        "DX4600",
        "hakimi-node-agent",
        "bili.danmaku_sample",
        "bili.video_fetch",
        "bili.upload_bfs",
        "bili.dynamic_create",
        "owner_bili_uid",
        "song_finder",
        "bili.search",
        "bili.trending",
        "bili.draft_dynamic",
    ):
        assert token in arch, f"Missing architecture.html token: {token}"

    nginx_conf = (ADMIN_DIR / "nginx.conf").read_text(encoding="utf-8")
    api_fallback_idx = nginx_conf.index("location /admin/api/ {")
    m_root = re.search(r"location = /admin/api/bili-account/drafts\s*\{([^}]*)\}", nginx_conf, re.S)
    assert m_root is not None, "Missing exact location for /admin/api/bili-account/drafts"
    root_block = m_root.group(1)
    assert "client_max_body_size 30m;" in root_block
    assert "proxy_request_buffering off;" in root_block
    assert "proxy_read_timeout 185s;" in root_block
    assert "proxy_send_timeout 185s;" in root_block
    assert "proxy_pass http://engine/admin/api/bili-account/drafts;" in root_block
    assert m_root.start() < api_fallback_idx

    m_sub = re.search(
        r"location \^~ /admin/api/bili-account/drafts/\s*\{([^}]*)\}", nginx_conf, re.S
    )
    assert m_sub is not None, "Missing prefix location for /admin/api/bili-account/drafts/"
    sub_block = m_sub.group(1)
    assert "proxy_read_timeout 185s;" in sub_block
    assert "proxy_send_timeout 185s;" in sub_block
    assert "proxy_pass http://engine/admin/api/bili-account/drafts/;" in sub_block
    assert m_sub.start() < api_fallback_idx


def test_bili_full_suite_js_policy_video_follows_and_drafts_blob_lifecycle():
    """Verify Full Bilibili Suite JS controls, UX hints, follows unfollow, and draft blob URLs."""
    find_js_engine("No JS engine available")
    all_ids = _all_ids()
    core_js = _read_js("01-core.js")
    bili_js = _read_js("07a-bili-memes.js")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    let blobSeq = 0;
    const revokedUrls = [];
    globalThis.URL = {{
      createObjectURL: () => 'blob:bili-draft-' + (++blobSeq),
      revokeObjectURL: (u) => revokedUrls.push(u)
    }};
    if (typeof btoa === 'undefined') {{
      globalThis.btoa = (s) => Buffer.from(s, 'binary').toString('base64');
    }}

    {core_js}
    const {{ $, logoutHooks }} = App.core;
    App.core.token = 'bili-suite-token';
    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};
    const notices = [];
    App.core.notice = (msg, err=false) => notices.push({{ msg, err }});
    const confirms = [];
    let nextConfirm = true;
    App.core.confirmDialog = async (msg, opts) => {{
      confirms.push({{ msg, opts }});
      return nextConfirm;
    }};
    const prompts = [];
    let nextPrompt = '内容需修改';
    App.core.promptDialog = async (title, opts) => {{
      prompts.push({{ title, opts }});
      return nextPrompt;
    }};

    const apiCalls = [];
    const rawCalls = [];
    let nasReady = true;
    let followsItems = [
      {{
        mid: '42001', uname: '测试UP', reason: '画质精良',
        source_bvid: 'BV1xx411c7mD', followed_at: 1733000000, status: 'followed'
      }}
    ];
    let draftsItems = [
      {{
        id: 'd1', status: 'pending_approval', source: 'patrol', text: '今天逛B站看到超酷视频',
        topic_hint: '巡逻见闻', source_ref: 'BV1xx411c7mD', image_count: 2,
        created_at: 1733000100, updated_at: 1733000100, published_at: null,
        dyn_id_str: '', error_code: ''
      }},
      {{
        id: 'd2', status: 'published', source: 'admin', text: '已发布动态',
        topic_hint: '', source_ref: '', image_count: 0,
        created_at: 1733000050, updated_at: 1733000060, published_at: 1733000070,
        dyn_id_str: '99887766', error_code: ''
      }},
      {{
        id: 'd3', status: 'publish_uncertain', source: 'patrol', text: '超时待核实',
        topic_hint: '', source_ref: '', image_count: 0,
        created_at: 1733000010, updated_at: 1733000010, published_at: null,
        dyn_id_str: '', error_code: 'timeout'
      }}
    ];

    App.core.api = async (path, method='GET', data, opts) => {{
      apiCalls.push({{ path, method, data, opts }});
      if (path === 'bili-account' && method === 'GET') {{
        return {{
          config: {{
            enabled: true, allow_like: false, allow_favorite: false,
            favorite_folder_id: '', daily_action_limit: 2,
            enable_danmaku: true, enable_sub_replies: true,
            allow_search: true, enable_rich_dynamics: true,
            allow_coin: false, daily_coin_limit: 1, coin_multiply: 1,
            min_coin_balance_reserve: 15,
            allow_follow: false, daily_follow_limit: 1, max_auto_follow_total: 25,
            owner_bili_uid: '', enable_owner_dm_watch: false,
            allow_owner_dm_reply: false, enable_inbox_digest: false,
            allow_dynamic_draft: false, daily_draft_limit: 3
          }},
          coin_balance: 42.5,
          auto_followed_count: 1,
          pending_drafts_count: 1,
          watch_history_counts: {{
            done: 3, processing: 0, retryable: 0, exhausted: 0, uncertain: 0
          }},
          credentials: {{ sessdata: true, bili_jct: true }},
          recent_runs: [], source: 'sqlite', credential_source: 'sqlite',
          timezone: 'Asia/Shanghai', actions_today: 0
        }};
      }}
      if (path === 'bili-account/video-watch' && method === 'GET') {{
        return {{
          config: {{
            enabled: true, max_seconds: 240, daily_limit: 5,
            prefer_nas_media: true, allow_long_audio_keyframes: true, max_audio_seconds: 1800
          }},
          nas_media_ready: nasReady,
          source: 'sqlite', attempts_today: 1, remaining_today: 4, recent_attempts: []
        }};
      }}
      if (path === 'bili-account/follows' && method === 'GET') {{
        return {{ items: followsItems, total: followsItems.length, max_total: 25 }};
      }}
      if (path.startsWith('bili-account/follows/') && method === 'DELETE') {{
        followsItems = [];
        return {{ ok: true, mid: '42001', status: 'unfollowed' }};
      }}
      if (path === 'bili-account/drafts' && method === 'GET') {{
        const pc = draftsItems.filter(x => x.status === 'pending_approval').length;
        return {{ items: draftsItems, pending_count: pc }};
      }}
      if (path === 'bili-account/drafts' && method === 'POST') {{
        return {{ draft: {{ id: 'd_new', status: 'pending_approval', ...data }} }};
      }}
      if (path === 'bili-account/drafts/d1' && method === 'PUT') {{
        draftsItems = draftsItems.map(d => d.id === 'd1' ? {{ ...d, text: data.text }} : d);
        return {{ draft: draftsItems[0] }};
      }}
      if (path.startsWith('bili-account/drafts/') && path.endsWith('/approve')) {{
        return {{ draft: {{ id: 'd1', status: 'published', dyn_id_str: '112233' }} }};
      }}
      if (path.startsWith('bili-account/drafts/') && path.endsWith('/reject')) {{
        return {{ draft: {{ id: 'd1', status: 'rejected' }} }};
      }}
      if (path === 'bili-account/check-inbox' && method === 'POST') {{
        return {{
          ok: true, owner_dm_videos: 2,
          inbox_counts: {{ reply: 3, at: 1, like: 5 }},
          summary: '发现 2 条 Owner 分享视频'
        }};
      }}
      return {{ ok: true }};
    }};

    App.core.apiRaw = async (path, method='GET') => {{
      rawCalls.push({{ path, method }});
      return {{ blob: async () => ({{ size: 128, type: 'image/jpeg' }}) }};
    }};

    $('bili-account').tagName = 'SECTION';
    $('bili-account').className = 'tab';
    $('bili-account').append($('bili-draft-compose'), $('bili-policy'), $('video-watch-policy'));
    $('bili-draft-text').tagName = 'TEXTAREA';
    $('bili-draft-topic').tagName = 'INPUT';
    $('bili-draft-compose').append($('bili-draft-text'), $('bili-draft-topic'));
    $('bili-allow-coin').tagName = $('bili-min-coin-reserve').tagName = 'INPUT';
    $('bili-allow-coin').type = 'checkbox';
    $('bili-policy').append($('bili-allow-coin'), $('bili-min-coin-reserve'));
    $('video-watch-seconds').tagName = 'INPUT';
    $('video-watch-limit').tagName = 'SELECT';
    $('video-watch-policy').append($('video-watch-seconds'), $('video-watch-limit'));
    const submits = {{}};
    for (const id of ['bili-policy', 'video-watch-policy', 'bili-credentials']) {{
      const submit = document.createElement('button');
      submit.setAttribute('type', 'submit');
      $(id).append(submit);
      submits[id] = submit;
    }}

    {bili_js}

    (async () => {{
      const patrolControls = [submits['bili-policy'], $('bili-reset'), $('bili-min-coin-reserve')];
      const watchControls = [submits['video-watch-policy'], $('video-watch-reset'),
        $('video-watch-seconds'), $('video-watch-limit')];
      const locked = controls => controls.every(c => c.disabled);
      const ready = controls => controls.every(c => !c.disabled);
      const healthyApi = App.core.api;
      let failPath = 'bili-account';
      App.core.api = (path, method='GET', ...rest) => path === failPath && method === 'GET'
        ? Promise.reject(Error('HTTP 503')) : healthyApi(path, method, ...rest);
      assert(locked(patrolControls) && locked(watchControls), 'initial policies must be locked');
      $('bili-refresh').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(locked(patrolControls) && locked(watchControls) && !$('bili-refresh').disabled,
        '503 must not allow saving default policies and retry must remain available');
      failPath = 'bili-account/video-watch';
      $('bili-refresh').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(ready(patrolControls) && locked(watchControls),
        'a failed video read must not prevent patrol edits');
      $('video-watch-policy').dispatch('submit');
      $('video-watch-reset').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(apiCalls.every(c => c.method === 'GET'), 'locked policies cannot mutate settings');
      App.core.api = healthyApi;
      notices.length = 0;

      // 1. Initial load populates summary pills, policy fields, NAS badge, follows & drafts
      await App.views.biliAccount({{ forceConfig: true }});
      await flush(20);
      assert(ready(watchControls), 'retry unlocks valid video settings');
      assert($('bili-coin-balance').textContent.includes('42.5 枚'), 'coin balance missing');
      assert(
        $('bili-summary-pills').textContent.includes('自主关注：1 / 25')
          && $('bili-summary-pills').textContent.includes('待审批草稿：1'),
        'summary pills mismatch'
      );
      assert($('bili-danmaku').checked === true, 'enable_danmaku must load true');
      assert($('bili-allow-coin').checked === false, 'allow_coin must default false');
      assert($('bili-owner-dm-reply').disabled === true, 'dm reply disabled without UID+watch');
      assert(
        $('video-watch-nas-badge').textContent.includes('NAS 媒体通道就绪'),
        'NAS ready badge missing'
      );
      assert($('video-watch-prefer-nas').checked === true, 'prefer_nas_media load mismatch');
      assert($('video-watch-long-audio').checked === true, 'long_audio load mismatch');
      assert($('video-watch-audio-seconds').value === '1800', 'max_audio_seconds load mismatch');

      // 2. Draft image previews use authenticated apiRaw (zero query params) -> blob: URLs
      assert(rawCalls.length === 2, 'expected 2 draft image apiRaw calls, got ' + rawCalls.length);
      assert(
        rawCalls[0].path === '/admin/api/bili-account/drafts/d1/image/0'
          && !rawCalls[0].path.includes('?'),
        'draft image must use query-free authenticated path: ' + rawCalls[0].path
      );
      const imgs = walk($('bili-drafts-list')).filter(n => n.tagName === 'IMG');
      assert(
        imgs.length === 2 && imgs[0].src.startsWith('blob:bili-draft-'),
        'draft image must bind blob: URL'
      );

      // Re-rendering drafts cleanly revokes previous blob: URLs
      revokedUrls.length = 0;
      await App.views.biliDrafts();
      await flush(20);
      assert(
        revokedUrls.includes('blob:bili-draft-1') && revokedUrls.includes('blob:bili-draft-2'),
        're-render must revoke old draft blob URLs: ' + JSON.stringify(revokedUrls)
      );

      // Status badges rendered for pending, published, and publish_uncertain
      const draftsTxt = $('bili-drafts-list').textContent;
      assert(
        draftsTxt.includes('待审批')
          && draftsTxt.includes('已发布')
          && draftsTxt.includes('状态待核实'),
        'draft status labels missing'
      );

      // 3. Owner DM UX guard: enabling UID + watch unlocks reply; saving sends all 22 keys
      $('bili-owner-uid').value = '888888';
      $('bili-owner-uid').dispatch('input');
      assert($('bili-owner-dm-reply').disabled === true, 'reply still disabled until watch on');
      $('bili-owner-dm-watch').checked = true;
      $('bili-owner-dm-watch').dispatch('change');
      assert($('bili-owner-dm-reply').disabled === false, 'reply unlocked with UID + watch');
      $('bili-owner-dm-reply').checked = true;
      $('bili-allow-coin').checked = true;
      $('bili-allow-draft').checked = true;
      $('video-watch-seconds').value = '365';
      $('video-watch-policy').dispatch('input', {{target: $('video-watch-seconds')}});

      apiCalls.length = 0;
      $('bili-policy').dispatch('submit');
      await Promise.all(pending.splice(0));
      const putPolicy = apiCalls.find(c => c.path === 'bili-account' && c.method === 'PUT');
      assert(Boolean(putPolicy), 'PUT bili-account not called');
      for (const key of [
        'enabled', 'allow_like', 'allow_favorite', 'favorite_folder_id', 'daily_action_limit',
        'enable_danmaku', 'enable_sub_replies', 'allow_search', 'enable_rich_dynamics',
        'allow_coin', 'daily_coin_limit', 'coin_multiply', 'min_coin_balance_reserve',
        'allow_follow', 'daily_follow_limit', 'max_auto_follow_total',
        'owner_bili_uid', 'enable_owner_dm_watch', 'allow_owner_dm_reply',
        'enable_inbox_digest', 'allow_dynamic_draft', 'daily_draft_limit'
      ]) {{
        assert(key in putPolicy.data, 'missing policy key in PUT: ' + key);
      }}
      assert(putPolicy.data.owner_bili_uid === '888888', 'owner_bili_uid mismatch');
      assert(putPolicy.data.allow_owner_dm_reply === true, 'allow_owner_dm_reply mismatch');
      assert($('video-watch-seconds').value === '365' && App.core.isFormDirty('video-watch-policy'),
        'saving patrol must preserve unsaved watch settings');
      $('bili-reset').dispatch('click');
      await Promise.all(pending.splice(0));
      assert($('video-watch-seconds').value === '365' && App.core.isFormDirty('video-watch-policy'),
        'resetting patrol must preserve unsaved watch settings');

      // 4. Video watch PUT sends NAS & long-audio fields + rejects invalid max_audio_seconds
      apiCalls.length = 0; notices.length = 0;
      $('video-watch-audio-seconds').value = '30';
      $('video-watch-policy').dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(apiCalls.length === 0, 'invalid max_audio_seconds < 60 must not PUT');
      assert(notices.some(n => n.err && n.msg.includes('60～3600')), 'audio range notice missing');

      $('video-watch-prefer-nas').checked = false;
      $('video-watch-audio-seconds').value = '2400';
      $('video-watch-policy').dispatch('submit');
      await Promise.all(pending.splice(0));
      const putVw = apiCalls.find(c => c.path === 'bili-account/video-watch' && c.method === 'PUT');
      assert(
        putVw && putVw.data.prefer_nas_media === false && putVw.data.max_audio_seconds === 2400,
        'video-watch PUT payload mismatch'
      );

      // 5. Check inbox button POSTs bili-account/check-inbox
      apiCalls.length = 0;
      $('bili-check-inbox').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        apiCalls.some(c => c.path === 'bili-account/check-inbox' && c.method === 'POST'),
        'check-inbox POST missing'
      );
      assert(
        $('bili-inbox-result').textContent.includes('投喂视频 2 条')
          && $('bili-inbox-result').textContent.includes('发现 2 条 Owner 分享视频'),
        'check-inbox readout mismatch'
      );

      // 6. Auto-followed UP list unfollow requires confirm and calls DELETE /follows/42001
      const unfollowBtn = walk($('bili-follows-table')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '取消关注'
      );
      assert(Boolean(unfollowBtn), 'unfollow button missing');
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      unfollowBtn.dispatch('click');
      await Promise.all(pending.splice(0));
      assert(confirms.length === 1 && confirms[0].opts.danger === true, 'unfollow danger confirm');
      assert(apiCalls.length === 0, 'cancelled unfollow must not DELETE');

      function delayList(load) {{
        const original = App.core.api;
        let resume;
        App.core.api = (...args) => {{
          const snapshot = original(...args);
          return new Promise(resolve => {{ resume = () => resolve(snapshot); }});
        }};
        const read = load();
        App.core.api = original;
        return async () => {{ resume(); await read; }};
      }}
      nextConfirm = true;
      const lateFollows = delayList(App.views.biliFollows);
      unfollowBtn.dispatch('click');
      await Promise.all(pending.splice(0));
      await lateFollows();
      assert(!$('bili-follows-table').textContent.includes('42001'),
        'late refresh must not restore an unfollowed account');
      assert(
        apiCalls.some(c => c.path === 'bili-account/follows/42001' && c.method === 'DELETE'),
        'confirmed unfollow DELETE missing'
      );

      // 7. Draft actions: edit+save (PUT), approve (confirm + PUT + POST), reject (prompt + POST)
      const findDraftBtn = (label) => walk($('bili-drafts-list')).find(
        n => n.tagName === 'BUTTON' && n.textContent === label
      );
      const editor = walk($('bili-drafts-list')).find(n => n.tagName === 'TEXTAREA');
      assert(Boolean(editor), 'pending draft editor missing');
      editor.value = '修改后的动态正文';
      apiCalls.length = 0;
      const lateDrafts = delayList(App.views.biliDrafts);
      findDraftBtn('保存修改').dispatch('click');
      await Promise.all(pending.splice(0));
      await lateDrafts();
      assert(walk($('bili-drafts-list')).find(n => n.tagName === 'TEXTAREA').value === editor.value,
        'late refresh must not revert a saved draft');
      assert(
        apiCalls.some(
          c => c.path === 'bili-account/drafts/d1' && c.method === 'PUT'
            && c.data.text === '修改后的动态正文'
        ),
        'draft save PUT missing'
      );

      // Approve requires confirm; cancel aborts
      confirms.length = 0; apiCalls.length = 0; nextConfirm = false;
      findDraftBtn('批准并发布').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(confirms.length === 1 && confirms[0].opts.danger === true, 'approve danger confirm');
      assert(apiCalls.length === 0, 'cancelled approve must not POST');

      // Confirm approve calls POST /approve with extended 180s timeout
      nextConfirm = true;
      findDraftBtn('批准并发布').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        apiCalls.some(
          c => c.path === 'bili-account/drafts/d1/approve' && c.method === 'POST'
            && c.opts?.timeout === 180000
        ),
        'confirmed approve POST with 180s timeout missing'
      );

      // Reject sends reason from promptDialog
      prompts.length = 0; apiCalls.length = 0; nextPrompt = '先不发这条';
      findDraftBtn('驳回').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(prompts.length === 1, 'reject must open promptDialog');
      assert(
        apiCalls.some(
          c => c.path === 'bili-account/drafts/d1/reject' && c.method === 'POST'
            && c.data.reason === '先不发这条'
        ),
        'reject POST with reason missing'
      );

      // Delete sends DELETE /drafts/d1
      confirms.length = 0; apiCalls.length = 0; nextConfirm = true;
      findDraftBtn('删除').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(
        apiCalls.some(c => c.path === 'bili-account/drafts/d1' && c.method === 'DELETE'),
        'delete draft DELETE missing'
      );

      // 8. Composer encodes picked images to base64 JSON (capped at 4) and POSTs /drafts
      notices.length = 0;
      const mkFile = (n) => ({{
        name: 'pic' + n + '.jpg',
        type: 'image/jpeg',
        size: 1024,
        arrayBuffer: async () => new Uint8Array([72, 105, 48 + n]).buffer
      }});
      $('bili-draft-images').files = [mkFile(1)];
      $('bili-draft-images').dispatch('change');
      $('bili-draft-compose').dispatch('change', {{target: $('bili-draft-images')}});
      assert(App.core.isFormDirty('bili-draft-compose'), 'image-only draft must be dirty');
      $('bili-draft-picked').querySelector('button').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(!App.core.isFormDirty('bili-draft-compose'), 'removing last image clears dirty');
      $('bili-draft-text').value = 'discarded';
      $('bili-draft-compose').dispatch('input', {{target: $('bili-draft-text')}});
      $('bili-draft-images').dispatch('change');
      $('bili-refresh').dispatch('click');
      await Promise.all(pending.splice(0));
      assert(!$('bili-draft-text').value && !$('bili-draft-picked').children.length
        && !App.core.isFormDirty('bili-draft-compose'), 'discard clears body and image list');
      $('bili-draft-text').value = 'fresh';
      apiCalls.length = 0;
      $('bili-draft-compose').dispatch('submit');
      await Promise.all(pending.splice(0));
      const fresh = apiCalls.find(c => c.path === 'bili-account/drafts' && c.method === 'POST');
      assert(fresh && !fresh.data.images, 'discarded images must never enter a later POST');

      // Editing an upcoming draft during the previous request must preserve the new input.
      let finishPost;
      const mockApi = App.core.api;
      App.core.api = (path, method, ...args) => path === 'bili-account/drafts' && method === 'POST'
        ? new Promise(resolve => {{ finishPost = resolve; }}) : mockApi(path, method, ...args);
      $('bili-draft-text').value = 'first';
      $('bili-draft-compose').dispatch('submit');
      $('bili-draft-text').value = 'second';
      $('bili-draft-compose').dispatch('input', {{target: $('bili-draft-text')}});
      $('bili-draft-images').files = [mkFile(2)];
      $('bili-draft-images').dispatch('change');
      finishPost({{}});
      await Promise.all(pending.splice(0));
      assert($('bili-draft-text').value === 'second' && $('bili-draft-picked').children.length === 1
        && App.core.isFormDirty('bili-draft-compose'), 'late response must keep new content');
      App.core.api = mockApi;
      $('bili-draft-clear').dispatch('click');

      // Explicit discard during image conversion must invalidate the pending submission.
      let finishImage;
      $('bili-draft-images').files = [{{ ...mkFile(3), arrayBuffer: () =>
        new Promise(resolve => {{ finishImage = resolve; }}) }}];
      $('bili-draft-images').dispatch('change');
      $('bili-draft-text').value = 'abandoned';
      apiCalls.length = 0;
      $('bili-draft-compose').dispatch('submit');
      $('bili-draft-clear').dispatch('click');
      finishImage(new Uint8Array([72]).buffer);
      await Promise.all(pending.splice(0));
      assert(!apiCalls.some(c => c.method === 'POST'), 'discard must stop image processing');

      $('bili-draft-images').files = [mkFile(1), mkFile(2), mkFile(3), mkFile(4), mkFile(5)];
      $('bili-draft-images').dispatch('change');
      assert(
        notices.some(n => n.err && n.msg.includes('跳过 1 张')),
        '5th image must be rejected with notice'
      );
      $('bili-draft-text').value = '手动新建一条动态';
      $('bili-draft-topic').value = '日常';
      apiCalls.length = 0;
      $('bili-draft-compose').dispatch('submit');
      await Promise.all(pending.splice(0));
      const postDraft = apiCalls.find(c => c.path === 'bili-account/drafts' && c.method === 'POST');
      assert(Boolean(postDraft), 'POST bili-account/drafts missing');
      assert(postDraft.opts?.timeout === 60000, 'POST bili-account/drafts must use 60s timeout');
      assert(
        postDraft.data.text === '手动新建一条动态'
          && postDraft.data.topic_hint === '日常'
          && Array.isArray(postDraft.data.images)
          && postDraft.data.images.length === 4
          && postDraft.data.images[0].mime_type === 'image/jpeg'
          && postDraft.data.images[0].data_b64 === btoa('Hi1'),
        'draft composer POST payload mismatch: ' + JSON.stringify(postDraft.data)
      );

      // Hold a refresh across a save. The following unrelated edit must not undo that save.
      const account = 'bili-account', watch = 'bili-account/video-watch';
      const defaults = {{
        [account]: {{ allow_coin: false, min_coin_balance_reserve: 15 }},
        [watch]: {{ max_seconds: 210, daily_limit: 6 }}
      }};
      const state = {{
        [account]: {{ allow_coin: true, min_coin_balance_reserve: 10 }},
        [watch]: {{ max_seconds: 180, daily_limit: 3 }}
      }};
      let pausePath, resume, pauseMethod = 'GET', failedRead;
      const mutations = [];
      App.core.api = async (path, method='GET', data) => {{
        if (!state[path]) return mockApi(path, method, data);
        if (method === 'GET' && path === failedRead) throw Error('HTTP 503');
        if (method !== 'GET') mutations.push(method);
        if (method === 'PUT') state[path] = data;
        if (method === 'DELETE') state[path] = defaults[path];
        const snapshot = {{ config: {{...state[path]}} }};
        if (method === pauseMethod && path === pausePath) {{
          pausePath = null;
          await new Promise(resolve => {{ resume = resolve; }});
        }}
        return snapshot;
      }};
      await App.views.biliAccount();
      for (const [path, form, id, key, field, value, other, extra, reset, edit, expected] of [
        [account, 'bili-policy', 'bili-allow-coin', 'allow_coin', 'checked', false,
          'bili-min-coin-reserve', '35', 'bili-reset', '45', '15'],
        [watch, 'video-watch-policy', 'video-watch-seconds', 'max_seconds', 'value', '390',
          'video-watch-limit', '5', 'video-watch-reset', '7', '6']
      ]) {{
        pausePath = path;
        $('bili-refresh').dispatch('click');
        const refresh = pending.shift();
        await flush(10);
        assert(!pausePath, 'refresh must start a GET for ' + path);
        $(id)[field] = value;
        $(form).dispatch('input', {{target: $(id)}});
        $(form).dispatch('submit');
        await Promise.all(pending.splice(0));
        resume();
        await refresh;
        assert($(id)[field] === value && !App.core.isFormDirty(form),
          'stale refresh must not roll back ' + id);
        $(other).value = extra;
        $(form).dispatch('input', {{target: $(other)}});
        $(form).dispatch('submit');
        await Promise.all(pending.splice(0));
        assert(String(state[path][key]) === String(value), 'later PUT must keep ' + key);

        pausePath = path;
        $(reset).dispatch('click');
        await flush(10);
        assert(!pausePath, 'reset must reload ' + path);
        $(other).value = edit;
        $(form).dispatch('input', {{target: $(other)}});
        resume();
        await Promise.all(pending.splice(0));
        assert($(other).value === edit && App.core.isFormDirty(form),
          'reset must retain later edits to ' + other);
        assert(String($(id)[field]) === String(defaults[path][key]), 'reset untouched ' + key);
        App.core.clearTabDirty('bili-account');
        assert($(other).value === expected, 'discard must restore reset value for ' + other);

        // An old draft must never replace a committed reset when its status refresh fails.
        for (const method of ['PUT', 'DELETE']) {{
          mutations.length = 0;
          pauseMethod = method;
          pausePath = failedRead = path;
          $(other).value = extra;
          $(form).dispatch('input', {{target: $(other)}});
          if (method === 'PUT') $(form).dispatch('submit');
          else $(reset).dispatch('click');
          await flush(10);
          assert(!pausePath && submits[form].disabled && $(reset).disabled && !$(other).disabled,
            'pending ' + method + ' must lock conflicting actions but allow edits to ' + form);
          $(other).value = edit;
          $(form).dispatch('input', {{target: $(other)}});
          $(form).dispatch('submit');
          $(reset).dispatch('click');
          resume();
          await Promise.all(pending.splice(0));
          assert(mutations.join() === method && !submits[form].disabled && !$(reset).disabled,
            'only the intended mutation should run for ' + form);
          assert($(other).value === edit && App.core.isFormDirty(form),
            'failed refresh must keep edits during ' + method);
          App.core.clearTabDirty('bili-account');
          assert($(other).value === (method === 'PUT' ? extra : expected),
            'discard must restore the committed ' + method + ' despite failed refresh');
        }}
        failedRead = null;
        pauseMethod = 'GET';
      }}
      // Patrol's extra watch GET overtakes the reset GET. Only edits made after reset survive.
      const watchForm = $('video-watch-policy');
      $('video-watch-seconds').value = '300';
      $('video-watch-limit').value = '5';
      watchForm.dispatch('input', {{target: $('video-watch-limit')}});
      pausePath = watch;
      $('video-watch-reset').dispatch('click');
      const pendingReset = pending.shift();
      await flush(10);
      assert(!pausePath, 'the watch reset must have reached its refresh');
      $('video-watch-seconds').value = '315';
      watchForm.dispatch('input', {{target: $('video-watch-seconds')}});
      $('bili-policy').dispatch('submit');
      await Promise.all(pending.splice(0));
      resume();
      await pendingReset;
      assert($('video-watch-seconds').value === '315' && $('video-watch-limit').value === '6'
        && App.core.isFormDirty(watchForm), 'the winning GET must finish the reset and keep edits');
      watchForm.dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(state[watch].daily_limit === 6 && state[watch].max_seconds === 315,
        'saving seconds must not restore the pre-reset daily limit');
      App.core.api = mockApi;

      // 9. Logout revokes draft blob URLs and clears new containers
      revokedUrls.length = 0;
      for (const fn of logoutHooks) fn();
      assert(revokedUrls.length > 0, 'logout must revoke draft blob URLs');
      assert($('bili-drafts-list').children.length === 0, 'logout must clear drafts list');
      assert($('bili-follows-table').children.length === 0, 'logout must clear follows table');
      assert($('bili-summary-pills').children.length === 0, 'logout must clear summary pills');
      assert($('video-watch-nas-badge').children.length === 0, 'logout must clear NAS badge');
      assert(locked(patrolControls) && locked(watchControls), 'logout locks both policy forms');

      emitOk('BILI_FULL_SUITE_ADMIN_OK');
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Bili Full-Suite JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "BILI_FULL_SUITE_ADMIN_OK" in proc.stdout
