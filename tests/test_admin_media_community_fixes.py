"""Regression tests for /admin identity, community, plugin bus, bili/memes, and songs fixes."""

from __future__ import annotations

from pathlib import Path

from admin.build import _IdCollector, audit_html, build_html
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
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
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
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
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
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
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
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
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
