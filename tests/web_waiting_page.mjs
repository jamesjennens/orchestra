// Node DOM-shim test for /p/{pid}/waiting, Wait times panel (/p/{pid}), and My work
// "Waiting on you" panel (kittrial-5bb.598 Slice 2).
//
// argv: shim URL, api.js URL, routes.js URL, waiting.js URL, work.js URL, project.js URL.
const [shimUrl, apiUrl, routesUrl, waitingUrl, workUrl, projectUrl] = process.argv.slice(2);
await import(shimUrl);
const { createApi } = await import(apiUrl);
const routes = await import(routesUrl);
const waitingView = await import(waitingUrl);
const workView = await import(workUrl);
const projectView = await import(projectUrl);

const PROJECT = {
  id: 'alpha',
  name: 'Alpha',
  role: 'coordinator',
  usable: true,
  archived: false,
  description: null,
  overdue_escalations: {
    total: 3,
    overdue_count: 2,
    unreached_count: 1,
    project_visible_count: 1,
    silent_count: 1,
    snoozed_count: 1,
  },
};

const WAIT_ITEMS = [
  {
    kind: 'wait',
    episode_id: 'ep-project-wide-1',
    task: 'alpha-1',
    title: 'Oldest <script>wait</script>',
    status: 'in_progress',
    lane: 'lane-a',
    actor: 'session-a',
    display_name: 'Lane A',
    waiting_on: 'coordinator',
    waiting_on_name: 'coordinator',
    started_at: '2026-11-22T00:00:00Z',
    age_seconds: 172800,
    expect_by: '2026-11-22T04:00:00Z',
    overdue: true,
    overdue_seconds: 158400,
    escalation_stage: 'project-visible',
    snoozed: true,
    snooze_count: 1,
    snooze: {
      until: '2026-11-25T12:00:00Z',
      reason: 'Waiting for <b>batch</b>',
      actor: 'usr_coord',
      actor_display: 'Coord Sam',
      waited_on_party: true,
      suppresses_owner_notice: false,
    },
  },
  {
    kind: 'wait',
    episode_id: 'ep-unreached-2',
    task: 'alpha-2',
    title: 'Second wait unreached',
    status: 'open',
    lane: 'lane-b',
    actor: 'session-b',
    display_name: 'Lane B',
    waiting_on: 'reviewer',
    waiting_on_name: 'reviewer',
    started_at: '2026-11-23T08:00:00Z',
    age_seconds: 28800,
    expect_by: '2026-11-23T12:00:00Z',
    overdue: true,
    overdue_seconds: 14400,
    escalation_stage: 'owner-not-reached',
    snoozed: false,
    snooze_count: 0,
    snooze: null,
  },
  {
    kind: 'wait',
    episode_id: 'ep-told-3',
    task: 'alpha-3',
    title: 'Third wait owner told',
    status: 'blocked',
    lane: 'lane-c',
    actor: 'session-c',
    display_name: 'Lane C',
    waiting_on: 'user',
    waiting_on_name: 'user',
    started_at: '2026-11-23T10:00:00Z',
    age_seconds: 21600,
    expect_by: '2026-11-23T12:00:00Z',
    overdue: true,
    overdue_seconds: 14400,
    escalation_stage: 'owner-notified',
    snoozed: false,
    snooze_count: 0,
    snooze: null,
  },
];

const SILENT_ITEMS = [
  {
    kind: 'silent-lane',
    silent: true,
    episode_id: 'ep-silent-4',
    task: 'alpha-4',
    title: 'Silent worker task',
    status: 'in_progress',
    lane: 'lane-d',
    actor: 'session-d',
    display_name: 'Lane D',
    waiting_on: null,
    waiting_on_name: null,
    started_at: '2026-11-23T06:00:00Z',
    age_seconds: 36000,
    expect_by: '2026-11-23T10:00:00Z',
    overdue: true,
    overdue_seconds: 21600,
    escalation_stage: 'overdue',
    snoozed: false,
    snooze_count: 0,
    snooze: null,
  },
];

const METRICS_PAYLOAD = {
  schema_version: 1,
  scope: 'all',
  days: 14,
  computed_at: '2026-11-24T16:00:00Z',
  by_target: [
    {
      day: '2026-11-24',
      waiting_on: 'coordinator',
      waiting_on_name: 'coordinator',
      resolved_members: [{ id: 'usr_coord', name: 'Coord Sam' }],
      answered: { count: 3, median_seconds: 1800, max_seconds: 7200 },
      closed_unanswered: { count: 1, max_seconds: 3600 },
      superseded: { count: 0, max_seconds: null },
      open_now: { open_count: 1, open_max_seconds: 172800 },
    },
  ],
  by_actor: [
    {
      day: '2026-11-24',
      actor: 'usr_coord',
      actor_name: 'Coord Sam',
      answered: { count: 3, median_seconds: 1800, max_seconds: 7200 },
    },
  ],
};

const calls = [];
const snoozePayloads = [];
let snoozeMode = 'ok';
let projectOverride = null;
let myWorkOverride = null;
let waitingExtra = null;

function transport(method, path, _headers, body) {
  calls.push(method + ' ' + path);
  if (method === 'GET' && path === '/v1/projects/alpha') {
    return Promise.resolve({ status: 200, data: projectOverride || PROJECT });
  }
  if (method === 'GET' && path.startsWith('/v1/projects/alpha/waiting/metrics')) {
    const query = new URLSearchParams(path.split('?')[1] || '');
    const days = Number(query.get('days') || 14);
    return Promise.resolve({ status: 200, data: Object.assign({}, METRICS_PAYLOAD, { days }) });
  }
  if (method === 'GET' && path.startsWith('/v1/projects/alpha/waiting')) {
    const query = new URLSearchParams(path.split('?')[1] || '');
    const flt = query.get('filter') || 'all';
    const silentHours = Number(query.get('silent_hours') || 4);
    return Promise.resolve({
      status: 200,
      data: Object.assign({
        schema_version: 1,
        project: 'alpha',
        scope: 'all',
        filter: flt,
        silent_hours: silentHours,
        total: flt === 'on-me' ? 1 : WAIT_ITEMS.length,
        overdue_count: flt === 'on-me' ? 1 : 3,
        unreached_count: flt === 'on-me' ? 0 : 1,
        project_visible_count: 1,
        snoozed_count: 1,
        silent_count: SILENT_ITEMS.length,
        can_snooze: true,
        items: flt === 'on-me' ? [WAIT_ITEMS[0]] : WAIT_ITEMS,
        silent: SILENT_ITEMS,
        next_cursor: null,
        silent_next_cursor: null,
      }, waitingExtra || {}),
    });
  }
  if (method === 'POST' && path === '/v1/projects/alpha/waiting/snooze') {
    const parsed = body ? JSON.parse(body) : {};
    snoozePayloads.push(parsed);
    if (snoozeMode === '503') {
      return Promise.resolve({
        status: 503,
        data: { error: { code: 'uncertain', message: 'Audit comment c-sn-503 recorded; outcome uncertain.', detail: { comment_id: 'c-sn-503' } } },
      });
    }
    if (snoozeMode === '422' || !parsed.until) {
      return Promise.resolve({
        status: 422,
        data: { error: { code: 'invalid', message: "A snooze requires an explicit future 'until' timestamp. Nothing was written." } },
      });
    }
    if (snoozeMode === '409') {
      return Promise.resolve({
        status: 409,
        data: { error: { code: 'conflict', message: 'A wait episode may be snoozed at most 2 times. Nothing was written.' } },
      });
    }
    return Promise.resolve({
      status: 201,
      data: {
        task: parsed.task,
        episode_id: parsed.episode_id,
        comment_id: 'c-sn-1',
        snooze: { until: parsed.until, reason: parsed.reason, waited_on_party: true, suppresses_owner_notice: false },
        snooze_count: 2,
        waited_on_party: true,
        suppresses_owner_notice: false,
      },
    });
  }
  if (method === 'GET' && path === '/v1/me/work') {
    if (myWorkOverride) return Promise.resolve({ status: 200, data: myWorkOverride });
    return Promise.resolve({
      status: 200,
      data: {
        assigned: [],
        to_review: [],
        waiting_on_you: {
          total: 1,
          overdue_count: 1,
          unreached_count: 1,
          snoozed_count: 0,
          silent_lanes_count: 1,
          items: [Object.assign({ project: 'alpha', project_name: 'Alpha' }, WAIT_ITEMS[1])],
          silent: [Object.assign({ project: 'alpha', project_name: 'Alpha' }, SILENT_ITEMS[0])],
        },
        agents: [],
        agent_prompts: [],
        truncated: false,
        unavailable: [],
        generated_at: '2026-11-24T16:00:00Z',
      },
    });
  }
  if (method === 'GET' && path.startsWith('/v1/me/contributions')) {
    return Promise.resolve({ status: 200, data: { items: [], total: 0 } });
  }
  if (method === 'GET' && path.startsWith('/v1/projects/alpha/tasks')) {
    return Promise.resolve({ status: 200, data: { items: [], total: 0, next_cursor: null, review_states_complete: true } });
  }
  return Promise.resolve({ status: 404, data: { error: { code: 'not_found', message: 'No such route' } } });
}

const ctx = {
  api: createApi(transport),
  href: (p) => '#' + p,
  go() {},
  query: new URLSearchParams(''),
  me: { id: 'usr_coord', superuser: false, display_name: 'Coord Sam' },
  render() {},
  refreshProjects: async () => {},
  projects: [PROJECT],
};

async function settle() {
  for (let i = 0; i < 40; i += 1) await new Promise((r) => setTimeout(r, 5));
}

function byAttr(root, tag, attr, val) {
  return Array.from(root.querySelectorAll(tag)).filter((el) =>
    val === undefined ? el.getAttribute(attr) != null : el.getAttribute(attr) === val);
}

// 1. Route matching & switcher
const matched = routes.matchRoute('/p/alpha/waiting');
const switched = routes.switchTarget('/p/alpha/waiting', 'beta', ['lanes', 'waiting']);

// 2. Waiting page default render (MUST NOT call /waiting/metrics!)
const page = await waitingView.waitingPage(ctx, { pid: 'alpha' });
await settle();

const callsBeforeMetrics = calls.slice();
const waitRows = byAttr(page, 'article', 'data-wait-row').map((el) => ({
  id: el.getAttribute('data-wait-row'),
  task: el.getAttribute('data-task'),
  kind: el.getAttribute('data-kind'),
  text: el.textContent,
}));
const stageChipValues = byAttr(page, 'span', 'data-stage').map((el) => ({
  stage: el.getAttribute('data-stage'),
  text: el.textContent,
}));
const antiSuppressCount = byAttr(page, 'div', 'data-snooze-anti-suppress', 'true').length;

// 3. Filter toggle -> Waiting on me
const onMeBtn = Array.from(page.querySelectorAll('button')).find((b) => b.textContent === 'Waiting on me');
await onMeBtn.dispatch('click');
await settle();
const callsAfterFilter = calls.slice();

// Switch back to All waits so all rows are present
const allBtn = Array.from(page.querySelectorAll('button')).find((b) => b.textContent === 'All waits');
await allBtn.dispatch('click');
await settle();

// 4. Snooze form validation 422, conflict 409, and success 201
const form = byAttr(page, 'form', 'data-snooze-form', 'ep-unreached-2')[0];
const inputs = Array.from(form.querySelectorAll('input'));
const untilIn = inputs.find((i) => i.getAttribute('name') === 'until');
const reasonIn = inputs.find((i) => i.getAttribute('name') === 'reason');
const errEl = byAttr(form, 'div', 'data-snooze-error', 'true')[0];

snoozeMode = '422';
untilIn.value = '';
reasonIn.value = 'No end time';
await form.dispatch('submit');
const err422 = errEl.textContent;

snoozeMode = '409';
untilIn.value = '2026-11-25T12:00:00Z';
reasonIn.value = 'Third renewal';
await form.dispatch('submit');
const err409 = errEl.textContent;

snoozeMode = '503';
untilIn.value = '2026-11-25T12:00:00Z';
reasonIn.value = 'Wait for release window';
await form.dispatch('submit');
const err503 = errEl.textContent;
const ridBeforeRetry = snoozePayloads[snoozePayloads.length - 1].request_id;

snoozeMode = 'ok';
await form.dispatch('submit');
await settle();
const errAfterOk = errEl.textContent;
const ridAfterRetry = snoozePayloads[snoozePayloads.length - 1].request_id;

// 5. Metrics tab lazy-load
const metricsBtn = byAttr(page, 'button', 'data-tab', 'metrics')[0];
await metricsBtn.dispatch('click');
await settle();
const callsAfterMetrics = calls.slice();
const targetTableText = byAttr(page, 'table', 'data-table', 'metrics-by-target').map((t) => t.textContent);
const actorTableText = byAttr(page, 'table', 'data-table', 'metrics-by-actor').map((t) => t.textContent);

// 6. My work waiting_on_you panel + workKey
const homeNode = await workView.home(ctx);
await settle();
const waitingPanel = byAttr(homeNode, 'section', 'data-panel', 'waiting-on-you');
const homeText = homeNode.textContent;

// 7. Project overview Wait times panel + overdue banner
const overviewNode = await projectView.overview(ctx, { pid: 'alpha' });
await settle();
const waitTimesNode = byAttr(overviewNode, 'section', 'data-panel', 'wait-times');
const overdueBannerNode = byAttr(overviewNode, 'div', 'data-banner', 'overdue-escalations');

// 8. r9 MUST 3 & 4 & 5 UI checks: failed-read unavailable states, journal warnings, and silent pager
projectOverride = Object.assign({}, PROJECT, {
  overdue_escalations: {
    total: 0, overdue_count: 0, unreached_count: 0, project_visible_count: 0,
    silent_count: 0, snoozed_count: 0, unavailable: true, error: 'forbidden',
  },
});
const overviewUnavailNode = await projectView.overview(ctx, { pid: 'alpha' });
await settle();
const overviewUnavailBanners = byAttr(overviewUnavailNode, 'div', 'data-banner', 'overdue-escalations');
projectOverride = null;

myWorkOverride = {
  assigned: [],
  to_review: [],
  waiting_on_you: {
    total: 0, overdue_count: 0, unreached_count: 0, snoozed_count: 0, silent_lanes_count: 0,
    items: [], silent: [], unavailable: [{ project: 'alpha', reason: 'forbidden' }], partial: true,
  },
  agents: [],
  agent_prompts: [],
  truncated: false,
  unavailable: [],
  generated_at: '2026-11-24T16:00:00Z',
};
const homeUnavailNode = await workView.home(ctx);
await settle();
const homeUnavailPanel = byAttr(homeUnavailNode, 'section', 'data-panel', 'waiting-on-you');
const homeUnavailBanner = byAttr(homeUnavailNode, 'div', 'data-waiting-unavailable', 'true');
const homeUnavailText = homeUnavailNode.textContent;
myWorkOverride = null;

// 9. r10 MUST 2 & MUST 3 DOM checks:
//    (a) 1 good project + 1 skipped/unavailable project: Waiting on you panel shows Unavailable chip + banner (NOT exact count)
myWorkOverride = {
  assigned: [],
  to_review: [],
  waiting_on_you: {
    total: 1, overdue_count: 1, unreached_count: 1, snoozed_count: 0, silent_lanes_count: 0,
    items: [Object.assign({ project: 'alpha', project_name: 'Alpha' }, WAIT_ITEMS[1])],
    silent: [],
    unavailable: [{ project: 'beta', reason: 'unavailable' }],
    partial: true,
    truncated: false,
  },
  agents: [],
  agent_prompts: [],
  truncated: false,
  unavailable: [{ project: 'beta', reason: 'unavailable' }],
  generated_at: '2026-11-24T16:00:00Z',
};
const homeMixedUnavailNode = await workView.home(ctx);
await settle();
const homeMixedUnavailPanel = byAttr(homeMixedUnavailNode, 'section', 'data-panel', 'waiting-on-you');
const homeMixedUnavailPartialChips = byAttr(homeMixedUnavailNode, 'span', 'data-waiting-partial', 'true');
const homeMixedUnavailBanners = byAttr(homeMixedUnavailNode, 'div', 'data-waiting-unavailable', 'true');
const homeMixedUnavailNavCounts = homeMixedUnavailPanel.length ? Array.from(homeMixedUnavailPanel[0].querySelectorAll('span')).filter((s) => s.getAttribute('class') === 'nav-count') : [];
myWorkOverride = null;

//    (b) 101 distinct waits clipped to 100 items: headline omits clipped '100 wait on you' key,
//        shows truncation banner, and Waiting on you panel shows 101.
const items100 = [];
for (let i = 0; i < 100; i += 1) {
  items100.push(Object.assign({}, WAIT_ITEMS[1], {
    project: 'alpha',
    project_name: 'Alpha',
    task: `alpha-w${String(i + 1).padStart(3, '0')}`,
    episode_id: `ep-w${i + 1}`,
  }));
}
myWorkOverride = {
  assigned: [],
  to_review: [],
  waiting_on_you: {
    total: 101, overdue_count: 0, unreached_count: 0, snoozed_count: 0, silent_lanes_count: 0,
    items: items100,
    silent: [],
    unavailable: [],
    partial: false,
    truncated: true,
  },
  agents: [],
  agent_prompts: [],
  truncated: false,
  unavailable: [],
  generated_at: '2026-11-24T16:00:00Z',
};
const home101Node = await workView.home(ctx);
await settle();
const home101Panel = byAttr(home101Node, 'section', 'data-panel', 'waiting-on-you');
const home101KeyNodes = byAttr(home101Node, 'div', 'data-key-source');
const home101Text = home101Node.textContent;
const home101PanelText = home101Panel.length ? home101Panel[0].textContent : '';
myWorkOverride = null;

waitingExtra = {
  snooze_journal_incomplete: true,
  snooze_journal_damaged_count: 2,
  snooze_journal_warnings: ['Snooze journal .wait-snoozes has 2 unreadable or damaged file(s).'],
  silent_count: 3,
  silent_next_cursor: 'cur-silent-2',
};
const damagedPage = await waitingView.waitingPage(ctx, { pid: 'alpha' });
await settle();
const journalWarnBanners = byAttr(damagedPage, 'div', 'data-banner', 'snooze-journal-warning');
const silentPagers = byAttr(damagedPage, 'div', 'data-pager', 'silent-lanes');
waitingExtra = null;

// r12 MUST 2: project with 1 unreadable task and 0 known waits vs fully readable 0-wait project
waitingExtra = {
  total: 0, overdue_count: 0, unreached_count: 0, project_visible_count: 0,
  snoozed_count: 0, silent_count: 0, items: [], silent: [],
  unreadable_count: 1,
  unreadable: [{ task: 'alpha-bad', title: 'Corrupt wait', actor: 'lane-a', flags: ['waits-unreadable'], waits_unreadable_reason: 'alpha-bad comment c-bad: created_at is not ISO-8601' }],
};
const unreadableOnlyPage = await waitingView.waitingPage(ctx, { pid: 'alpha' });
await settle();
const unreadableOnlyText = unreadableOnlyPage.textContent;
const unreadableTaskBanners = byAttr(unreadableOnlyPage, 'div', 'data-banner', 'unreadable-tasks');
const unreadableJournalBanners = byAttr(unreadableOnlyPage, 'div', 'data-banner', 'snooze-journal-warning');
const unreadableSections = byAttr(unreadableOnlyPage, 'div', 'data-section', 'unreadable-tasks');

// Fully readable 0-wait project preserves exact 'No open waits' zero state
waitingExtra = {
  total: 0, overdue_count: 0, unreached_count: 0, project_visible_count: 0,
  snoozed_count: 0, silent_count: 0, items: [], silent: [],
  unreadable_count: 0, unreadable: [],
};
const cleanEmptyPage = await waitingView.waitingPage(ctx, { pid: 'alpha' });
await settle();
const cleanEmptyText = cleanEmptyPage.textContent;
const cleanEmptyUnreadableBanners = byAttr(cleanEmptyPage, 'div', 'data-banner', 'unreadable-tasks');
function countLiteralNullTextNodes(root) {
  let count = 0;
  function walk(node) {
    if (!node) return;
    const kids = node._childNodes || node.childNodes || node.children || [];
    for (const c of kids) {
      if (typeof c === 'string') {
        if (c === 'null' || c === 'undefined') count++;
      } else if (c && (c.nodeType === 3 || c.constructor?.name === 'Text')) {
        const txt = String(c.data ?? c.textContent ?? '');
        if (txt === 'null' || txt === 'undefined') count++;
      } else {
        walk(c);
      }
    }
  }
  walk(root);
  return count;
}
const cleanEmptyNullNodes = countLiteralNullTextNodes(cleanEmptyPage);
const unreadableOnlyNullNodes = countLiteralNullTextNodes(unreadableOnlyPage);
const defaultPageNullNodes = countLiteralNullTextNodes(page);
waitingExtra = null;

// Project overview banner with unreadable task (0 overdue, partial=true, distinct from snooze journal)
projectOverride = Object.assign({}, PROJECT, {
  overdue_escalations: {
    total: 0, overdue_count: 0, unreached_count: 0, project_visible_count: 0,
    silent_count: 0, snoozed_count: 0, unreadable_count: 1, unavailable: false, partial: true,
  },
});
const overviewUnreadableNode = await projectView.overview(ctx, { pid: 'alpha' });
await settle();
const overviewUnreadableBanners = byAttr(overviewUnreadableNode, 'div', 'data-banner', 'overdue-escalations');
projectOverride = null;

// My work with 1 unreadable task and 0 known waits -> partial panel, no exact headline count, distinct from snooze journal
myWorkOverride = {
  assigned: [],
  to_review: [],
  waiting_on_you: {
    total: 0, overdue_count: 0, unreached_count: 0, snoozed_count: 0,
    silent_lanes_count: 0, unreadable_count: 1,
    items: [], silent: [], unavailable: [], partial: true, truncated: false,
  },
  agents: [],
  agent_prompts: [],
  truncated: false,
  unavailable: [],
  generated_at: '2026-11-24T16:00:00Z',
};
const homeUnreadableNode = await workView.home(ctx);
await settle();
const homeUnreadablePanel = byAttr(homeUnreadableNode, 'section', 'data-panel', 'waiting-on-you');
const homeUnreadableKeyNodes = byAttr(homeUnreadableNode, 'div', 'data-key-source');
const homeUnreadablePanelText = homeUnreadablePanel.length ? homeUnreadablePanel[0].textContent : '';
myWorkOverride = null;

// 10. kittrial-5bb.644 DOM checks: the stale group with its own pager (G3), the flagged-task advisory and
//     the row chip + reason for a tolerant row (H2a), the 'no-wait' ids (G4), the age bound banner (G3).
const flaggedItem = Object.assign({}, WAIT_ITEMS[0], {
  warnings: ['waits-unreadable'],
  waits_unreadable_reason: 'alpha-1 comment c-1: created_at is not ISO-8601',
});
const damagedItem = Object.assign({}, WAIT_ITEMS[1], {
  warnings: ['review_history_damaged'],
});
const staleItem = Object.assign({}, WAIT_ITEMS[2], {
  episode_id: 'ep-stale-9', task: 'alpha-9', title: 'Stale wait', started_at: '2026-11-08T00:00:00Z',
  age_seconds: 15 * 86400, overdue: true, overdue_seconds: 13 * 86400, snoozed: false, snooze_count: 0, snooze: null,
});
waitingExtra = {
  total: 2, overdue_count: 2, unreached_count: 1, project_visible_count: 1, snoozed_count: 0,
  silent_count: 0, items: [flaggedItem, damagedItem], silent: [],
  stale: [staleItem], stale_count: 2, stale_next_cursor: 'cur-stale-2',
  unreadable_tasks: [{ task: 'alpha-1', lane: 'lane-a', actor: 'session-a', display_name: 'Lane A',
    reason: 'alpha-1 comment c-1: created_at is not ISO-8601' }],
  unreadable_tasks_count: 1,
  no_wait_count: 2, no_wait_tasks: ['alpha-n1', 'alpha-n2'],
  max_age_hours: 2400, aged_out_count: 3,
};
const flaggedPage = await waitingView.waitingPage(ctx, { pid: 'alpha' });
await settle();
const staleSections = byAttr(flaggedPage, 'div', 'data-section', 'stale-waits');
const stalePagers = byAttr(flaggedPage, 'div', 'data-pager', 'stale-waits');
const staleChips = byAttr(flaggedPage, 'span', 'data-stale-count');
const staleRows = staleSections.length ? byAttr(staleSections[0], 'article', 'data-wait-row') : [];
const unreadableHistoryBanners = byAttr(flaggedPage, 'div', 'data-banner', 'unreadable-history');
const unreadableHistorySections = byAttr(flaggedPage, 'div', 'data-section', 'unreadable-history');
const unreadableHistoryTasks = byAttr(flaggedPage, 'div', 'data-unreadable-history-task');
const unreadableHistoryLinks = unreadableHistorySections.length
  ? Array.from(unreadableHistorySections[0].querySelectorAll('a')).map((a) => a.getAttribute('href')) : [];
const flaggedChips = byAttr(flaggedPage, 'span', 'data-flag', 'waits-unreadable');
const damagedChips = byAttr(flaggedPage, 'span', 'data-flag', 'review-history-damaged');
const reasonNodes = byAttr(flaggedPage, 'div', 'data-wait-unreadable-reason', 'true');
const unreadableTasksChips = byAttr(flaggedPage, 'span', 'data-unreadable-tasks-count');
const noWaitSections = byAttr(flaggedPage, 'details', 'data-section', 'no-wait-tasks');
const noWaitChips = byAttr(flaggedPage, 'span', 'data-no-wait-count');
const noWaitLinks = noWaitSections.length ? Array.from(noWaitSections[0].querySelectorAll('a')).map((a) => a.textContent) : [];
const maxAgeBanners = byAttr(flaggedPage, 'div', 'data-banner', 'max-age');
const flaggedPageOpenRows = byAttr(flaggedPage, 'article', 'data-wait-row').filter((el) =>
  el.getAttribute('data-task') !== 'alpha-9');
const staleNext = stalePagers.length
  ? Array.from(stalePagers[0].querySelectorAll('button')).find((b) => b.textContent === 'Next') : null;
if (staleNext) {
  await staleNext.dispatch('click');
  await settle();
}
const staleCursorCalls = calls.filter((c) => c.includes('stale_cursor=cur-stale-2'));
waitingExtra = null;

// My work: a stale wait on the user is listed, with the stale and flagged counts as chips and a notice.
myWorkOverride = {
  assigned: [],
  to_review: [],
  waiting_on_you: {
    total: 0, overdue_count: 0, unreached_count: 0, snoozed_count: 0, silent_lanes_count: 0, unreadable_count: 0,
    stale_waits_count: 1, unreadable_tasks_count: 1,
    items: [], silent: [],
    stale: [Object.assign({ project: 'alpha', project_name: 'Alpha' }, staleItem)],
    unavailable: [], partial: true, truncated: false,
  },
  agents: [],
  agent_prompts: [],
  truncated: false,
  unavailable: [],
  generated_at: '2026-11-24T16:00:00Z',
};
const homeStaleNode = await workView.home(ctx);
await settle();
const homeStalePanel = byAttr(homeStaleNode, 'section', 'data-panel', 'waiting-on-you');
const homeStaleChips = byAttr(homeStaleNode, 'span', 'data-stale-count');
const homeFlaggedChips = byAttr(homeStaleNode, 'span', 'data-unreadable-tasks-count');
const homeStaleRows = homeStalePanel.length ? byAttr(homeStalePanel[0], 'article', 'data-wait-row') : [];
const homeStaleText = homeStalePanel.length ? homeStalePanel[0].textContent : '';
myWorkOverride = null;

console.log(JSON.stringify({
  staleSectionCount: staleSections.length,
  staleChipText: staleChips.length ? staleChips[0].textContent : '',
  staleRowTasks: staleRows.map((r) => r.getAttribute('data-task')),
  stalePagerText: stalePagers.length ? stalePagers[0].textContent : '',
  staleCursorSent: staleCursorCalls.length,
  unreadableHistoryBannerText: unreadableHistoryBanners.length ? unreadableHistoryBanners[0].textContent : '',
  unreadableHistorySectionCount: unreadableHistorySections.length,
  unreadableHistoryTaskIds: unreadableHistoryTasks.map((el) => el.getAttribute('data-unreadable-history-task')),
  unreadableHistoryLinks,
  unreadableHistoryText: unreadableHistorySections.length ? unreadableHistorySections[0].textContent : '',
  flaggedChipCount: flaggedChips.length,
  damagedChipCount: damagedChips.length,
  reasonNodeText: reasonNodes.length ? reasonNodes[0].textContent : '',
  unreadableTasksChipText: unreadableTasksChips.length ? unreadableTasksChips[0].textContent : '',
  noWaitSectionCount: noWaitSections.length,
  noWaitChipCount: noWaitChips.length,
  noWaitLinks,
  maxAgeBannerText: maxAgeBanners.length ? maxAgeBanners[0].textContent : '',
  flaggedPageOpenRowTasks: flaggedPageOpenRows.map((r) => r.getAttribute('data-task')),
  homeStaleHasPanel: homeStalePanel.length === 1,
  homeStaleChipText: homeStaleChips.length ? homeStaleChips[0].textContent : '',
  homeFlaggedChipText: homeFlaggedChips.length ? homeFlaggedChips[0].textContent : '',
  homeStaleRowTasks: homeStaleRows.map((r) => r.getAttribute('data-task')),
  homeStaleText,
  matched,
  sectionLabel: routes.SECTION_LABELS.waiting,
  switched,
  metricsCalledOnDefaultLoad: callsBeforeMetrics.some((c) => c.includes('/waiting/metrics')),
  waitRowOrder: waitRows.map((r) => r.task),
  waitRowKinds: waitRows.map((r) => r.kind),
  stageChipValues,
  antiSuppressCount,
  scriptTagCount: Array.from(page.querySelectorAll('script')).length,
  onMeCalled: callsAfterFilter.some((c) => c.includes('filter=on-me')),
  snoozePayloads,
  err422,
  err409,
  err503,
  ridBeforeRetry,
  ridAfterRetry,
  errAfterOk,
  metricsCalledOnTab: callsAfterMetrics.some((c) => c.includes('/waiting/metrics?days=14')),
  targetTableText,
  actorTableText,
  myWorkHasWaitingPanel: waitingPanel.length === 1,
  myWorkWaitingText: waitingPanel.length ? waitingPanel[0].textContent : '',
  myWorkKeyText: homeText,
  overviewWaitTimesText: waitTimesNode.length ? waitTimesNode[0].textContent : '',
  overviewBannerText: overdueBannerNode.length ? overdueBannerNode[0].textContent : '',
  overviewUnavailBannerText: overviewUnavailBanners.length ? overviewUnavailBanners[0].textContent : '',
  overviewUnavailAttr: overviewUnavailBanners.length ? overviewUnavailBanners[0].getAttribute('data-unavailable') : null,
  homeUnavailHasPanel: homeUnavailPanel.length === 1,
  homeUnavailBannerText: homeUnavailBanner.length ? homeUnavailBanner[0].textContent : '',
  homeUnavailText,
  homeMixedUnavailHasPanel: homeMixedUnavailPanel.length === 1,
  homeMixedUnavailHasPartialChip: homeMixedUnavailPartialChips.length === 1,
  homeMixedUnavailNavCountLen: homeMixedUnavailNavCounts.length,
  homeMixedUnavailBannerText: homeMixedUnavailBanners.length ? homeMixedUnavailBanners[0].textContent : '',
  home101HasKey: home101KeyNodes.length > 0,
  home101HasClippedHeadline: home101Text.includes('100 wait on you'),
  home101HasTruncBanner: home101Text.includes('more work than one page shows'),
  home101PanelText,
  journalWarnText: journalWarnBanners.length ? journalWarnBanners[0].textContent : '',
  hasSilentPager: silentPagers.length === 1,
  silentPagerText: silentPagers.length ? silentPagers[0].textContent : '',
  unreadableOnlyText,
  unreadableTaskBannerText: unreadableTaskBanners.length ? unreadableTaskBanners[0].textContent : '',
  unreadableJournalBannerCount: unreadableJournalBanners.length,
  unreadableSectionCount: unreadableSections.length,
  cleanEmptyText,
  cleanEmptyUnreadableBannerCount: cleanEmptyUnreadableBanners.length,
  cleanEmptyNullNodes,
  unreadableOnlyNullNodes,
  defaultPageNullNodes,
  overviewUnreadableBannerText: overviewUnreadableBanners.length ? overviewUnreadableBanners[0].textContent : '',
  overviewUnreadablePartialAttr: overviewUnreadableBanners.length ? overviewUnreadableBanners[0].getAttribute('data-partial') : null,
  homeUnreadableHasPanel: homeUnreadablePanel.length === 1,
  homeUnreadableHasKey: homeUnreadableKeyNodes.length > 0,
  homeUnreadablePanelText,
}));
