// Slice 2 web UI tests (kittrial-5bb.650.4, plan section 7.1 item 3):
//   1. Route table for /p/{pid}/scores beside lanes
//   2. Project Scores tab (web/js/views/project.js::scoresPanel): three tables (by lane, by (lane,
//      model), by model), window toggle (7/30/90/all), explicit unassessed display, coverage and
//      scope banner, a local filter, and the 404 fallback
//   3. Assignment picker (web/js/views/task.js::assignmentForm): include_scores=true on every roster
//      page, the compact score line on a scored choice, the unscored note, hidden when unassigned or
//      when the server sent no scores_window_days
//   4. /agents lazy score badge (web/js/views/agents.js::list): agents render before /v1/scores
//      answers, badges fill once it does, survive a redraw with no second read, hide on failure
//
// Runs the view modules under Node against a stubbed transport; prints one JSON object of
// observations, and tests/test_web_agent_scores.py asserts on it.
//
// argv: shim URL, api.js URL, routes.js URL, project.js URL, task.js URL, agents.js URL.
const [shimUrl, apiUrl, routesUrl, projectUrl, taskUrl, agentsUrl] = process.argv.slice(2);
await import(shimUrl);
globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
globalThis.window = { isSecureContext: false, addEventListener() {}, scrollTo() {} };

const { createApi } = await import(apiUrl);
const routes = await import(routesUrl);
const projectView = await import(projectUrl);
const taskView = await import(taskUrl);
const agentsView = await import(agentsUrl);

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settle = async () => { for (let i = 0; i < 8; i++) await pause(10); };

const PROJECT = { id: 'alpha', name: 'Alpha', role: 'owner', can_coordinate: true, usable: true, archived: false };

// The server's row shape (agent_scores.compute_scores): the page reads the nested blocks, so a flat
// fixture would pass a page reading the wrong keys. The coverage counts are the server's own.
const KINDS = { 'test-claim': 0, citation: 0, scope: 0, repro: 0, other: 0, 'attest-failed': 0 };
const NO_SAMPLES = { count: 0, median_seconds: null, p95_seconds: null, max_seconds: null, mean_seconds: null };
function laneStats(extra) {
  return {
    rounds: { tasks_delivered: 4, tasks_approved: 3, total_rounds: 5, max_rounds: 2, first_round_approvals: 2,
      first_round_approval_rate: 0.67, withdrawn_count: 0, mean_rounds: 1.33, median_rounds: 1 },
    builder_findings: { blocking_received: 1, note_received: 2, resolved_by_revision: 1, downgraded_to_note: 0,
      resolved_by_reviewer: 0, recommend_notes_received: 0, standards_must_fail: null, standards_should_fail: null },
    reviewer_findings: { reviews_completed: 1, request_changes_count: 1, approve_count: 0, recommend_count: 0,
      decline_review_count: 0, blocking_raised: 2, note_raised: 1, findings_overturned: 0, attest_count: 0, attest_failed_count: 0 },
    honest_totals: { claims_held: 5, claims_refuted: 1, claims_did_not_match: 1,
      claims_did_not_match_by_kind: Object.assign({ 'test-claim': 1 }, KINDS), attest_failed: 0, attest_verified: 0,
      assessed_count: 6, unassessed_count: 2, honest_rate: 5 / 6, self_assessments_ignored: 0,
      assessments_voided: 0, assessments_superseded: 0, inline_mismatch_tags: 0 },
    turnaround: { delivery_to_verdict: { count: 4, median_seconds: 900, p95_seconds: 3600, max_seconds: 3600, mean_seconds: 1200 },
      delivery_to_recommend: NO_SAMPLES, verdict_to_respond: NO_SAMPLES,
      verdict_to_next_round: { count: 1, median_seconds: 1800, p95_seconds: 1800, max_seconds: 1800, mean_seconds: 1800 } },
    stalls: { waiting_on_others_overdue: 1, waited_on_overdue_as_target: 0, needs_investigation_episodes: 0,
      stalled_nudges: 0, own_job_overdue: 0, own_move_stalls_total: 1 },
    ...extra,
  };
}
function quietStats(extra) {
  const row = laneStats(extra);
  row.rounds = { tasks_delivered: 1, tasks_approved: 0, total_rounds: 1, max_rounds: 1, first_round_approvals: 0,
    first_round_approval_rate: null, withdrawn_count: 0, mean_rounds: null, median_rounds: null };
  row.builder_findings.blocking_received = 0;
  row.builder_findings.note_received = 0;
  Object.assign(row.reviewer_findings, { reviews_completed: 0, request_changes_count: 0, blocking_raised: 0, note_raised: 0 });
  Object.assign(row.honest_totals, { claims_held: 0, claims_refuted: 0, claims_did_not_match: 0,
    claims_did_not_match_by_kind: Object.assign({}, KINDS), assessed_count: 0, unassessed_count: 1, honest_rate: null });
  row.turnaround = { delivery_to_verdict: NO_SAMPLES, delivery_to_recommend: NO_SAMPLES, verdict_to_respond: NO_SAMPLES, verdict_to_next_round: NO_SAMPLES };
  Object.assign(row.stalls, { waiting_on_others_overdue: 0, own_move_stalls_total: 0 });
  return row;
}
function scores(days, scope) {
  return {
    schema: 'scores-v1', generated_at: '2026-12-04T12:00:00Z', window_days: days === 'all' ? null : Number(days),
    scope, scope_basis: scope === 'all' ? 'project-role' : 'own', scope_role: scope === 'all' ? 'owner' : null,
    by_lane: [laneStats({ actor: 'session-alpha' }), quietStats({ actor: 'session-beta' })],
    by_lane_model: [laneStats({ actor: 'session-alpha', model: 'glm-5.4' })],
    by_model: [Object.assign(laneStats({ model: 'glm-5.4' }), { actor_count: 2 })],
    coverage: { tasks: 12, comments: 40, malformed_records: 1, unreadable_count: 0,
      window_start: '2026-11-04T16:24:40Z', cache_hit: true },
  };
}

const out = {};
// Each section records its own failure, so one broken surface fails only its own assertions.
async function section(name, fn) {
  try { await fn(); } catch (error) { out[name + 'Error'] = String(error && error.stack || error).slice(0, 400); }
}

await section('route', async () => {
  const matched = routes.matchRoute('/p/alpha/scores');
  out.route = { name: matched && matched.name, params: matched && matched.params, label: routes.SECTION_LABELS.scores };
});

await section('scores', async () => {
  const calls = [];
  let answer = 'ok';
  let scope = 'all';
  const transport = (method, path) => {
    calls.push([method, path]);
    if (path.startsWith('/v1/projects/alpha/scores?')) {
      if (answer === '404') return Promise.resolve({ status: 404, data: { error: { code: 'not_found', message: 'no such route' } } });
      return Promise.resolve({ status: 200, data: scores(new URL('http://local' + path).searchParams.get('days'), scope) });
    }
    return Promise.resolve({ status: 200, data: {} });
  };
  const ctx = { api: createApi(transport), href: (route) => '#' + route, go() {}, query: {}, render() {},
    me: { id: 'usr_alex', superuser: false }, projects: [PROJECT] };

  const panel = projectView.scoresPanel(ctx, PROJECT);
  await settle();
  const tables = () => panel.all((e) => e.attributes['data-scores-table'] !== undefined).map((t) => ({
    kind: t.attributes['data-scores-table'],
    rows: t.all((r) => r.attributes['data-score-row'] !== undefined).map((r) => ({
      row: r.attributes['data-score-row'],
      cols: Object.fromEntries(r.all((c) => c.attributes['data-col'] !== undefined)
        .map((c) => [c.attributes['data-col'], c.textContent])),
    })),
  }));
  const pressed = () => Object.fromEntries(panel.all((e) => e.attributes['data-window'] !== undefined)
    .map((b) => [b.attributes['data-window'], b.attributes['aria-pressed']]));
  const banner = () => { const b = panel.all((e) => e.attributes['data-scores-scope'] !== undefined)[0]; return b ? b.textContent : null; };

  out.scores = { first: calls.slice(), pressed: pressed(), banner: banner(), tables: tables() };

  const click = async (value) => { panel.all((e) => e.attributes['data-window'] === value)[0].dispatch('click'); await settle(); };
  await click('7');
  out.scores.after7 = { calls: calls.slice(), pressed: pressed() };
  await click('all');
  out.scores.afterAll = { calls: calls.slice(), pressed: pressed(), banner: banner() };

  // The filter narrows the rows in hand: a lane by its whole actor (the kit's id rule), a model by
  // part of its name; neither asks the server again.
  const before = calls.length;
  const search = panel.all((e) => e.tagName === 'INPUT' && e.attributes['data-filter'] === 'scores')[0];
  const rowsNow = () => tables().map((t) => [t.kind, t.rows.map((r) => r.row)]);
  search.value = 'session-beta';
  search.dispatch('input');
  await settle();
  const byActor = rowsNow();
  search.value = 'glm';
  search.dispatch('input');
  await settle();
  out.scores.filter = { extraCalls: calls.length - before, byActor, byModel: rowsNow() };

  scope = 'own';
  const own = projectView.scoresPanel(ctx, PROJECT);
  await settle();
  out.scores.ownBanner = own.all((e) => e.attributes['data-scores-scope'] !== undefined)[0].textContent;

  answer = '404';
  const missing = projectView.scoresPanel(ctx, PROJECT);
  await settle();
  out.scores.missing = missing.textContent;
});

await section('picker', async () => {
  const calls = [];
  let withScores = true;
  const candidate = (actor, name, kind, summary) => ({ actor, name, kind, ...(withScores ? { score_summary: summary } : {}) });
  const transport = (method, path) => {
    calls.push([method, path]);
    if (!path.startsWith('/v1/projects/alpha/assignment-roster?')) return Promise.resolve({ status: 200, data: {} });
    const params = new URL('http://local' + path).searchParams;
    const page = params.get('cursor') === 'cur-2'
      ? { items: [candidate('usr_cora', 'Cora', 'user', null)], more: false, next_cursor: null }
      : { items: [candidate('session-alpha', 'Alpha Worker', 'agent',
        { model: 'glm-5.4', rounds_avg: 1.33, tasks_approved: 3, honest_claims: '5/6', blocking_per_round: 0.2,
          median_reply_s: 900, recent_stalls: 1 })], more: true, next_cursor: 'cur-2' };
    return Promise.resolve({ status: 200, data: Object.assign({ schema_version: 1, total: 2, offset: 0,
      note: 'Roster note.' }, withScores ? { scores_window_days: 30 } : {}, page) });
  };
  const ctx = { api: createApi(transport), setDirty() {}, render() {} };
  const pick = (assignee) => taskView.assignmentForm(ctx, 'alpha', 't-1', { id: 't-1', assignee });
  const load = async (form) => {
    form.all((e) => e.tagName === 'BUTTON' && e.textContent === 'Load assignment roster')[0].dispatch('click');
    await settle();
  };
  const state = (form) => {
    const line = form.all((e) => e.attributes['data-score-summary'] === 'true')[0];
    const note = form.all((e) => e.attributes['data-score-note'] === 'true')[0];
    return { lineHidden: Boolean(line.hidden), line: line.textContent, noteHidden: Boolean(note.hidden), note: note.textContent };
  };

  const form = pick('session-alpha');
  await load(form);
  const select = form.all((e) => e.tagName === 'SELECT')[0];
  const chosen = select.value;
  const onScored = state(form);
  select.value = 'usr_cora'; select.dispatch('change');
  const onUnscored = state(form);
  select.value = ''; select.dispatch('change');
  const onUnassigned = state(form);
  out.picker = { calls: calls.slice(), options: select.all((o) => o.tagName === 'OPTION').map((o) => o.value), chosen,
    onScored, onUnscored, onUnassigned };

  withScores = false;
  const legacy = pick('session-alpha');
  await load(legacy);
  out.picker.legacy = { calls: calls.slice(2), onScored: state(legacy) };
});

await section('agents', async () => {
  const calls = [];
  let release = null;
  let failing = false;
  const agent = (id, name, actor) => ({ id, name, display_name: name, actor, owner: 'usr_alex', owner_display_name: 'Alex',
    enabled: true, projects: ['alpha'], coordinates: [], credentials: [], scopes: ['tasks'], scopes_source: 'set',
    attention: { state: 'idle', counts: { claimable: 0 } } });
  const AGENTS = [agent('agt_heron', 'Heron', 'session-alpha'), agent('agt_lark', 'Lark', 'session-quiet')];
  const transport = (method, path) => {
    const p = path.split('?')[0];
    calls.push([method, path]);
    if (p === '/v1/agents') return Promise.resolve({ status: 200, data: { items: AGENTS, total: 2, next_cursor: null, multiple_owners: false } });
    if (p === '/v1/scores') {
      if (failing) return Promise.resolve({ status: 503, data: { error: { code: 'unavailable', message: 'busy' } } });
      return new Promise((resolve) => { release = () => resolve({ status: 200, data: scores('30', 'all') }); });
    }
    return Promise.resolve({ status: 200, data: { items: [] } });
  };
  const ctx = { api: createApi(transport), href: (route) => '#' + route, go() {}, query: {}, render() {},
    me: { id: 'usr_alex', superuser: false }, projects: [PROJECT] };
  const badges = (root) => Object.fromEntries(root.all((e) => e.attributes['data-agent-score'] !== undefined)
    .map((e) => [e.attributes['data-agent-score'], { hidden: Boolean(e.hidden), text: e.textContent }]));
  const scoreCalls = () => calls.filter(([, path]) => path.startsWith('/v1/scores?')).map(([, path]) => path);

  const page = await agentsView.list(ctx);
  await settle();
  const before = { cards: page.all((e) => e.attributes['data-agent'] !== undefined).length, badges: badges(page), scoreCalls: scoreCalls() };

  release();
  await settle();
  const after = { badges: badges(page), scoreCalls: scoreCalls() };

  // A filter change redraws the cards: the badge comes back from the answer in hand, with no new read.
  const project = page.all((e) => e.attributes['data-agent-filter'] === 'project')[0];
  project.value = 'alpha';
  project.dispatch('change');
  await settle();
  const redrawn = { badges: badges(page), scoreCalls: scoreCalls() };

  failing = true;
  const failed = await agentsView.list(ctx);
  await settle();
  out.agents = { before, after, redrawn, failed: { cards: failed.all((e) => e.attributes['data-agent'] !== undefined).length,
    badges: badges(failed), scoreCalls: scoreCalls().slice(1) } };
});

console.log(JSON.stringify(out));
