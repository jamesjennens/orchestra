// kittrial-5bb.522 slice 5b: My work's optional project filter (docs/design/PROJECT_CROSS_SECTION_DESIGN.md §2, §6,
// §7 slice 5, §8 Q3). Boots web/js/app.js under Node (tests/web_dom_shim.mjs) against a stub transport that records
// every request, and observes the page only through the DOM, the address and the request log. It imports nothing the
// slice adds, so at 54b3f6e0 each new behaviour is a missing observation, not a crash.
//
// argv: shim URL, web/js directory URL (with a trailing slash), mode.
//   mode 'unfiltered': only the serialized unfiltered pages (the golden, and the host-independence check);
//   mode 'all': those and every other observation. Prints one JSON object; tests/test_my_work_filter_522s5.py asserts.
//
// The page must read the same on every host: the clock, the time zone and the locale-dependent formatters are fixed
// BEFORE web/js loads (dom.js builds its RelativeTimeFormat at import). KITTRIAL_522S5_FREE_CLOCK=1 leaves the real
// time zone and formatters in place: a test-only switch, the mutant of the host-independence check.
const [shimUrl, js, mode] = process.argv.slice(2);
const NOW = '2026-12-24T12:00:00.000Z';
const RealDate = Date;
class FixedDate extends RealDate {
  constructor(...args) { if (args.length) super(...args); else super(NOW); }
  static now() { return RealDate.parse(NOW); }
}
globalThis.Date = FixedDate;
if (process.env.KITTRIAL_522S5_FREE_CLOCK !== '1') {
  process.env.TZ = 'UTC';
  const RealRTF = Intl.RelativeTimeFormat;
  Intl.RelativeTimeFormat = function FixedRTF(_locale, options) { return new RealRTF('en-GB', options); };
  RealDate.prototype.toLocaleString = function fixed() { return this.toISOString().replace('T', ' ').slice(0, 19); };
  RealDate.prototype.toLocaleTimeString = function fixed() { return this.toISOString().slice(11, 16); };
}
await import(shimUrl);

// The address: a plain assignment to location.hash is a navigation (a new history entry); replaceState is not.
const address = { hash: '', pushes: [], replaces: [] };
globalThis.location = {
  get hash() { return address.hash; },
  set hash(value) { address.hash = value.startsWith('#') ? value : '#' + value; address.pushes.push(address.hash); },
  origin: 'http://page.origin.example', reload() {},
};
globalThis.history = { replaceState(_s, _t, url) { address.hash = url; address.replaces.push(url); } };
let listeners = {};
globalThis.window = { isSecureContext: false, scrollTo() {},
  addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); } };

const app = await import(js + 'app.js');
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// ---- the fixture: facts written here -------------------------------------------------------------------------
const HOUR = 3600 * 1000;
const ago = (hours) => new RealDate(RealDate.parse(NOW) - hours * HOUR).toISOString();
const ME = 'usr_owen';
const project = (id, name, role, extra) => ({ id, name, role, archived: false, usable: true, program: false, members: [ME, 'usr_sam'], ...extra });
const projectsFor = (role) => [
  project('alpha', 'Alpha', role),
  project('beta', 'Beta', role === 'owner' ? 'contributor' : role),
  project('gamma', 'Gamma', role),
  project('delta', 'Delta', role),                                    // read, and holding no task row
  project('omega', 'Omega', role, { archived: true }),
];
const step = (who, text) => ({ who, text });
const row = (pid, name, id, extra) => ({ project_id: pid, project_name: name, id, title: 'Task ' + id, status: 'open', priority: 2, ...extra });
const ROWS = {
  a1: row('alpha', 'Alpha', 'a1', { assignee: ME, review_state: 'none', updated_at: ago(30), next_action: step('assignee', 'Deliver a contribution') }),
  a2: row('alpha', 'Alpha', 'a2', { assignee: 'usr_sam', review_state: 'awaiting-review', waiting_since: ago(48), next_action: step('owner', 'Review the delivered contribution') }),
  a3: row('alpha', 'Alpha', 'a3', { assignee: 'usr_sam', review_state: 'approved', waiting_since: ago(24), recommended: true, next_action: step('owner', 'Integrate the approved contribution') }),
  a4: row('alpha', 'Alpha', 'a4', { assignee: ME, review_state: 'changes-requested', updated_at: ago(20), next_action: step('assignee', 'Address the requested changes') }),
  a5: row('alpha', 'Alpha', 'a5', { assignee: ME, review_state: 'none', requirement_record: true, requirement_state: 'awaiting-acceptance', next_action: step('owner', 'Accept it on the Requirements page') }),
  b1: row('beta', 'Beta', 'b1', { assignee: ME, review_state: 'none', blocked: true, updated_at: ago(70), next_action: step('assignee', 'Deliver a contribution') }),
  b2: row('beta', 'Beta', 'b2', { assignee: 'usr_sam', review_state: 'awaiting-review', waiting_since: ago(5), pending_request_ids: ['req-1'], next_action: step('owner', 'Review the delivered contribution') }),
  b3: row('beta', 'Beta', 'b3', { assignee: ME, review_state: 'changes-requested', updated_at: ago(10), next_action: step('assignee', 'Address the requested changes') }),
  b4: row('beta', 'Beta', 'b4', { assignee: ME, review_state: 'changes-requested', updated_at: ago(12), next_action: step('assignee', 'Address the requested changes') }),
};
const wait = (pid, name, task, age) => ({ project: pid, project_name: name, task, title: 'Wait ' + task, episode_id: 'ep-' + task, lane: 'lane-' + task,
  waiting_on: ME, waiting_on_name: 'Owen', age_seconds: age, expect_by: ago(-6) });
// Everything a My work read can carry, so every panel is on the page.
const myWork = (role, extra) => ({
  assigned: [ROWS.a1, ROWS.a4, ROWS.a5, ROWS.b1, ROWS.b3, ROWS.b4],
  to_review: ['owner', 'coordinator', 'superuser'].includes(role) ? [ROWS.a2, ROWS.a3, ROWS.b2] : [],
  to_review_note: role === 'owner' ? 'Work of your own party is not listed here.' : null,
  waiting_on_you: { items: [wait('alpha', 'Alpha', 'a9', 7200), wait('beta', 'Beta', 'b9', 3600)], silent: [], total: 2, overdue_count: 1,
    unreached_count: 0, snoozed_count: 3, silent_lanes_count: 0, unavailable: [] },
  interview_notices: [{ message: 'An interview in Beta was answered.', project: 'beta', interview_id: 'iv1' }],
  agent_credential_warnings: [{ agent_name: 'Wren', expires_at: ago(-48), expiry_warning: 'urgent' }],
  owner_attention: { open_todos: 4, unread_replies: 2 },
  agents: [{ id: 'agent_w', name: 'Wren', owner: ME, enabled: true, tool: 'codex', working_directory: '/home/x/wren', projects: ['alpha', 'beta'],
    last_seen_at: ago(3), items: [{ project_id: 'beta', task_id: 'b7', title: 'Agent task', text: 'Address the changes' }],
    attention: { state: 'changes-requested', summary: 'Address the changes', counts: { claimable: 0 } } },
  { id: 'agent_i', name: 'Idris', owner: ME, enabled: true, tool: 'claude', projects: ['alpha'], items: [], attention: { state: 'idle', summary: null, counts: { claimable: 5 } } }],
  agent_prompts: [{ kind: 'work', label: 'Copy prompt for Wren', text: 'prompt', agent_name: 'Wren', items: 3, omitted: 1 },
    { kind: 'empty', label: 'Copy note for Idris', text: 'note', agent_name: 'Idris', items: 0 }],
  truncated: false, unavailable: [], generated_at: NOW, ...extra,
});
const CONTRIBUTIONS = { total: 9, next_cursor: 'c2', truncated: false, unavailable: [], items: [
  { key: 'K-1', project: 'beta', project_name: 'Beta', title: { text: 'A proposal' }, state: 'submitted', age_days: 2 }] };
const INCOMPLETE = { unavailable: [{ project: 'gamma', reason: 'busy' }] };

// ---- booting a page ------------------------------------------------------------------------------------------
class Store {
  constructor() { this.map = new Map(); this.sets = []; this.removes = []; }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { this.sets.push([k, String(v)]); this.map.set(k, String(v)); }
  removeItem(k) { this.removes.push(k); this.map.delete(k); }
}
async function boot(hash, { role = 'owner', remembered = null, projects = null, work = {} } = {}) {
  listeners = {};
  document.body.replaceChildren();
  document.activeElement = document.body;
  address.hash = hash; address.pushes = []; address.replaces = [];
  const store = new Store();
  if (remembered) store.map.set('orchestra.lastProject.' + ME, remembered);
  const page = { log: [], store, pending: 0 };
  const listed = projects || projectsFor(role);
  const answer = (method, path) => {
    const [p] = path.split('?');
    if (p === '/v1/sessions/current') return { status: 200, data: { user: { id: ME, username: 'owen', display_name: 'Owen', superuser: role === 'superuser' }, csrf_token: 'tok' } };
    if (p === '/v1/projects') return { status: 200, data: { items: listed } };
    if (p === '/v1/me/work') return { status: 200, data: myWork(role, work) };
    if (p === '/v1/me/contributions') return { status: 200, data: CONTRIBUTIONS };
    const one = /^\/v1\/projects\/([^/]+)$/.exec(p);
    if (one) return { status: 200, data: listed.find((x) => x.id === one[1]) || null };
    return { status: 200, data: { items: [], total: 0, next_cursor: null } };
  };
  const transport = async (method, path) => {
    page.log.push(method + ' ' + path);
    page.pending += 1;
    await pause(0);
    page.pending -= 1;
    return JSON.parse(JSON.stringify(answer(method, path)));
  };
  page.root = document.createElement('div');
  page.settle = async () => {
    for (let quiet = 0, turns = 0; quiet < 3 && turns < 400; turns += 1) { await pause(1); quiet = page.pending ? 0 : quiet + 1; }
  };
  page.goto = async (next) => { address.hash = next; for (const fn of listeners.hashchange || []) await fn({}); await page.settle(); };
  page.main = () => page.root.all((e) => e.attributes.id === 'main')[0];
  await app.start(page.root, { transport, storage: store });
  await page.settle();
  return page;
}

// ---- reading a page ------------------------------------------------------------------------------------------
// The canonical form: tag, sorted attributes, the properties h() sets (dom.js:9-13), listened events, children.
function serialize(node, skip) {
  if (!node.tagName) return node.textContent;
  const props = {};
  if (node.className) props.className = node.className;
  for (const key of ['hidden', 'disabled', 'selected', 'checked']) if (node[key]) props[key] = true;
  if (['INPUT', 'SELECT', 'TEXTAREA', 'OPTION'].includes(node.tagName) && node.value !== '') props.value = String(node.value);
  if (Object.keys(node.dataset).length) props.dataset = Object.fromEntries(Object.entries(node.dataset).sort());
  const events = Object.keys(node.listeners).sort();
  return [node.tagName, Object.fromEntries(Object.entries(node.attributes).sort(([a], [b]) => (a < b ? -1 : 1))), props, events,
    [...node.childNodes].filter((child) => !(skip && skip(child))).map((child) => serialize(child, skip))];
}
const isFilterDiv = (node) => Boolean(node.tagName === 'DIV' && node.attributes['data-work-filter'] !== undefined);
const has = (e, name) => String(e.className || '').split(/\s+/).includes(name);
function counts(main) {
  const text = (test) => main.all(test).map((e) => e.textContent);
  return { navCount: text((e) => has(e, 'nav-count')), keyNum: text((e) => has(e, 'key-num')), keyLabel: text((e) => has(e, 'key-label')),
    chips: text((e) => has(e, 'chip') && /\d/.test(e.textContent)), lede: text((e) => has(e, 'lede')),
    contributions: text((e) => e.tagName === 'SPAN' && e.textContent.startsWith('Showing your newest')) };
}
const whole = (page) => JSON.stringify(serialize(page.main()));
const unfiltered = (page) => ({ main: JSON.stringify(serialize(page.main(), isFilterDiv)), counts: counts(page.main()), requests: page.log.slice().sort() });

const filterDivs = (page) => page.main().all(isFilterDiv);
const div = (page) => filterDivs(page)[0] || null;
const inDiv = (page, test) => (div(page) ? div(page).all(test) : []);
const button = (page, label) => inDiv(page, (e) => e.tagName === 'BUTTON' && e.textContent === label)[0] || null;
const select = (page) => inDiv(page, (e) => e.tagName === 'SELECT')[0] || null;
const describeNode = (e) => (!e || !e.tagName ? null : e === document.body ? 'BODY' : e.tagName === 'SELECT' ? 'SELECT' : `${e.tagName} ${e.textContent}`);
async function press(page, label) {
  const b = button(page, label);
  if (!b) return false;
  await b.dispatch('click'); await page.settle(); return true;
}
async function choose(page, value) {
  const s = select(page);
  if (!s) return false;
  s.value = value; await s.dispatch('change'); await page.settle(); return true;
}
const TITLES = ['Revisions requested', 'Waiting for your review', 'Assigned to you'];
function look(page) {
  const main = page.main();
  const s = select(page);
  const showing = main.all((e) => e.attributes['data-showing'] !== undefined);
  const last = div(page) && [...div(page).children].pop();
  const unread = main.all((e) => e.attributes['data-work-unread'] !== undefined)[0];
  const next = main.all((e) => e.attributes['data-next-action'] !== undefined)[0];
  const tables = {};
  for (const section of main.all((e) => e.tagName === 'SECTION')) {
    const h2 = section.all((e) => e.tagName === 'H2')[0];
    const title = h2 && TITLES.find((t) => h2.textContent.startsWith(t));
    if (title) tables[title] = { count: section.all((e) => has(e, 'nav-count'))[0].textContent,
      rows: section.all((e) => has(e, 'task-list-title')).map((a) => a.attributes.href.split('/t/')[1]) };
  }
  return {
    hash: address.hash,
    filterDivs: filterDivs(page).length,
    buttons: inDiv(page, (e) => e.tagName === 'BUTTON').map((b) => ({ text: b.textContent, pressed: b.getAttribute('aria-pressed'),
      expanded: b.getAttribute('aria-expanded'), controls: b.getAttribute('aria-controls') })),
    select: s && { id: s.getAttribute('id'), hidden: Boolean(s.hidden), value: s.value,
      options: s.all((e) => e.tagName === 'OPTION').map((o) => [o.value, o.textContent, Boolean(o.selected)]) },
    showing: showing.map((e) => e.textContent), showingIsLast: Boolean(showing.length && last === showing[0]),
    tables, emptyLines: main.all((e) => has(e, 'empty-line')).map((e) => ({ text: e.textContent, count: e.all((c) => has(c, 'nav-count')).map((c) => c.textContent) })),
    cut: main.all((e) => e.attributes['data-work-cut'] !== undefined).map((e) => [e.textContent, e.all((a) => a.tagName === 'A').map((a) => a.attributes.href)]),
    unread: unread ? { text: unread.textContent, links: unread.all((e) => e.tagName === 'A').map((a) => [a.attributes.href, a.textContent]) } : null,
    reviewNotes: main.all((e) => e.attributes['data-to-review-note'] !== undefined).length,
    lede: main.all((e) => has(e, 'lede')).map((e) => e.textContent)[0] || null,
    key: main.all((e) => has(e, 'key-num') || has(e, 'key-label')).map((e) => e.textContent),
    next: next ? [next.attributes['data-next-action'], next.textContent] : null,
    waiting: main.all((e) => e.attributes['data-wait-row'] !== undefined).map((e) => e.attributes['data-task']),
    navCounts: main.all((e) => has(e, 'nav-count')).map((e) => e.textContent),
    banner: main.all((e) => e.tagName === 'DIV' && String(e.className) === 'banner').length,
    order: [...main.all((e) => has(e, 'stack'))[0].children].map((e) => (isFilterDiv(e) ? 'FILTER' : e.tagName === 'HEADER' ? 'HEAD'
      : (e.all((c) => c.tagName === 'H2')[0] || e).textContent.replace(/\d.*$/, '').trim().slice(0, 28))),
    focus: describeNode(document.activeElement), pushes: address.pushes.slice(), replaces: address.replaces.slice(), title: document.title,
  };
}

const out = { errors: {}, unfiltered: {} };
async function section(name, fn) {
  try { out[name] = await fn(); } catch (error) { out.errors[name] = String((error && error.stack) || error).slice(0, 800); }
}

for (const role of ['owner', 'viewer']) {
  for (const [kind, work] of [['complete', {}], ['incomplete', INCOMPLETE]]) {
    try { out.unfiltered[`${role}/${kind}`] = unfiltered(await boot('#/', { role, remembered: 'alpha', work })); } catch (error) { out.errors[`unfiltered ${role}/${kind}`] = String(error.stack); }
  }
}

if (mode === 'all') {
  await section('noFilterSpellings', async () => {
    const seen = {};
    for (const query of ['?project=all', '?project=']) for (const role of ['owner', 'viewer']) {
      seen[role + ' ' + query] = unfiltered(await boot('#/' + query, { role, remembered: 'alpha' }));
    }
    return seen;
  });

  // The chip, step by step, with the request log of each step.
  await section('walk', async () => {
    const page = await boot('#/', { remembered: 'alpha' });
    const seen = { start: look(page), startDiv: div(page) ? serialize(div(page)) : null, startWhole: whole(page), bootLog: page.log.slice() };
    page.log.length = 0;
    seen.pressedAlpha = await press(page, 'Only Alpha'); seen.alpha = look(page);
    seen.pressedChange = await press(page, 'change'); seen.afterChange = look(page);
    seen.choseBeta = await choose(page, 'beta'); seen.beta = look(page);
    seen.choseDelta = await choose(page, 'delta'); seen.delta = look(page);
    seen.pressedShowAll = await press(page, 'show all projects'); seen.all = look(page); seen.allWhole = whole(page);
    seen.pressedAgain = await press(page, 'Only Alpha'); await press(page, 'Only Alpha'); seen.unpressed = look(page); seen.unpressedWhole = whole(page);
    await press(page, 'Only Alpha'); seen.choseAll = await choose(page, 'all'); seen.selectAll = look(page); seen.selectAllWhole = whole(page);
    seen.log = page.log.slice(); seen.stored = page.store.sets.slice(); seen.removed = page.store.removes.slice();
    return seen;
  });

  await section('disclosure', async () => {
    const seen = {};
    for (const [name, label, remembered] of [['other', 'Other project…', 'alpha'], ['filterBy', 'Filter by project…', null]]) {
      const page = await boot('#/', { remembered });
      const before = look(page); const pressed = await press(page, label); const open = look(page);
      await press(page, label);
      seen[name] = { before, pressed, open, shut: look(page) };
      await press(page, label);
      seen[name].chose = await choose(page, 'beta'); seen[name].chosen = look(page);
      await press(page, 'show all projects'); seen[name].cleared = look(page);
    }
    return seen;
  });

  await section('lastOpened', async () => {
    const page = await boot('#/', { remembered: 'alpha' });
    const before = look(page);
    await page.goto('#/p/beta/how');
    await page.goto('#/');
    return { before, after: look(page) };
  });

  await section('urlWins', async () => {
    const page = await boot('#/?project=beta', { remembered: 'alpha' });
    return { look: look(page), stored: page.store.sets.slice(), removed: page.store.removes.slice(), remembered: page.store.getItem('orchestra.lastProject.' + ME) };
  });

  // Another tab opened a project while this page stayed: one this page's list lacks (joined since), or one it holds.
  await section('twoTabs', async () => {
    const seen = {};
    for (const other of ['newly', 'beta']) {
      const page = await boot('#/', { remembered: 'alpha' });
      page.store.map.set('orchestra.lastProject.' + ME, other);
      const steps = [];
      const note = (did) => steps.push({ did, labels: look(page).buttons.map((b) => b.text), stored: page.store.getItem('orchestra.lastProject.' + ME) });
      note(await press(page, 'Other project…')); note(await press(page, 'Other project…'));
      note(await press(page, 'Only Alpha')); note(await choose(page, 'beta')); note(await press(page, 'show all projects'));
      seen[other] = { steps, sets: page.store.sets.slice(), removes: page.store.removes.slice() };
    }
    return seen;
  });

  // Refresh under a filter reads the page again and keeps the filter.
  await section('refresh', async () => {
    const page = await boot('#/?project=beta', { remembered: 'alpha' });
    page.log.length = 0;
    await page.main().all((e) => e.tagName === 'BUTTON' && e.textContent === 'Refresh')[0].dispatch('click');
    await page.settle();
    return { look: look(page), log: page.log.slice().sort() };
  });

  // A page already left: its chip writes nothing on the next page's address.
  await section('lateClick', async () => {
    const page = await boot('#/', { remembered: 'alpha' });
    const chip = button(page, 'Only Alpha');
    await page.goto('#/projects');
    address.replaces = [];
    if (chip) await chip.dispatch('click');
    await page.settle();
    return { had: Boolean(chip), hash: address.hash, replaces: address.replaces.slice() };
  });

  // What My work did not read: each case by its URL, and as the remembered project.
  const many = Array.from({ length: 55 }, (_, i) => project(`p${i + 1}`, `Project ${i + 1}`, 'contributor'));
  const CASES = {
    nonmember: { pid: 'zeta', role: 'superuser', projects: [...projectsFor('superuser'), project('zeta', 'Zeta', 'superuser', { members: ['usr_sam'] })] },
    pastBound: { pid: 'p51', role: 'contributor', projects: many, work: { assigned: [], to_review: [], waiting_on_you: null } },
    unavailable: { pid: 'gamma', work: INCOMPLETE },
    archived: { pid: 'omega' },
    unknown: { pid: 'ghost' },
  };
  await section('unread', async () => {
    const seen = {};
    for (const [name, { pid, ...options }] of Object.entries(CASES)) {
      const page = await boot('#/?project=' + pid, { remembered: 'alpha', ...options });
      seen[name] = { byUrl: look(page) };
      page.log.length = 0;
      seen[name].returned = await choose(page, 'all'); seen[name].back = look(page); seen[name].log = page.log.slice();
      seen[name].remembered = look(await boot('#/', { ...options, remembered: pid }));
    }
    // the last project inside the bound is read; the select of an unread page can also pick another project
    seen.p50 = look(await boot('#/?project=p50', { role: 'contributor', projects: many }));
    const page = await boot('#/?project=ghost', { remembered: 'alpha' });
    await choose(page, 'beta'); seen.ghostToBeta = look(page);
    await choose(page, 'all'); seen.ghostToAll = whole(page);
    return seen;
  });

  // The unread project cannot be opened either.
  await section('unusable', async () => {
    const projects = projectsFor('owner').map((p) => (p.id === 'gamma' ? { ...p, usable: false } : p));
    return look(await boot('#/?project=gamma', { projects, remembered: 'alpha', work: INCOMPLETE }));
  });

  // Blanks around a project's id, and nothing but blanks.
  await section('blanks', async () => {
    const seen = {};
    for (const query of ['%20', '+%09', 'id:%20']) seen[query] = unfiltered(await boot('#/?project=' + query, { remembered: 'alpha' }));
    return { blank: seen, padded: look(await boot('#/?project=%20beta%20', { remembered: 'alpha' })) };
  });

  // The server cut the rows (100 a list) or a read was incomplete: a filtered list may lack rows.
  await section('cut', async () => {
    const page = await boot('#/?project=delta', { remembered: 'alpha', work: { truncated: true } });
    const seen = { delta: look(page) };
    await choose(page, 'alpha'); seen.alpha = look(page);
    await press(page, 'show all projects'); seen.all = look(page);
    return seen;
  });

  // A project joined since the page read the project list: the answer holds its rows, so it was read.
  await section('joined', async () => {
    const projects = projectsFor('owner').filter((p) => p.id !== 'beta');
    return look(await boot('#/?project=beta', { projects, remembered: 'alpha' }));
  });
  // The same, where the joined project is in one list of the answer only.
  await section('joinedOneList', async () => {
    const waits = (lists) => ({ waiting_on_you: { items: [], silent: [], total: 1, overdue_count: 0, unreached_count: 0, snoozed_count: 0,
      silent_lanes_count: 0, unavailable: [], ...lists } });
    const one = wait('newly', 'Newly Joined', 'n1', 60);
    const seen = {};
    for (const [name, work] of Object.entries({
      to_review: { to_review: [ROWS.a2, row('newly', 'Newly Joined', 'n1', { assignee: 'usr_sam', review_state: 'awaiting-review', waiting_since: ago(1) })] },
      waiting_items: waits({ items: [one] }),
      waiting_silent: waits({ silent: [{ ...one, kind: 'silent-lane' }], silent_lanes_count: 1 }),
    })) seen[name] = look(await boot('#/?project=newly', { remembered: 'alpha', work }));
    return seen;
  });

  await section('encoding', async () => {
    const projects = [project('all', 'Everything', 'owner'), project('alpha', 'Alpha', 'owner'), project('beta', 'Beta', 'owner')];
    const byUrl = look(await boot('#/?project=id:all', { projects }));
    const plain = look(await boot('#/?project=all', { projects }));
    const page = await boot('#/', { projects, remembered: 'all' });
    await press(page, 'Only Everything');
    return { byUrl, plain, byChip: look(page) };
  });

  // Each role: the requests with the filter off, on, changed and cleared.
  await section('roles', async () => {
    const seen = {};
    for (const role of ['viewer', 'contributor', 'coordinator', 'owner', 'superuser']) {
      const page = await boot('#/', { role, remembered: 'alpha' });
      const off = page.log.slice().sort(); page.log.length = 0;
      const steps = { on: await press(page, 'Only Alpha'), onHash: address.hash };
      steps.changed = await choose(page, 'beta'); steps.changedHash = address.hash;
      steps.cleared = await press(page, 'show all projects'); steps.clearedHash = address.hash;
      steps.log = page.log.slice();
      const loaded = await boot('#/?project=alpha', { role, remembered: 'alpha' });
      seen[role] = { off, ...steps, loadedFiltered: loaded.log.slice().sort(), loadedShowing: look(loaded).showing };
    }
    return seen;
  });

  await section('switchProject', async () => {
    const page = await boot('#/?project=alpha', { remembered: 'alpha' });
    const switcher = page.root.all((e) => e.attributes.id === 'project-switch')[0];
    switcher.value = 'beta';
    await switcher.dispatch('change'); await page.settle();
    return { hash: address.hash };
  });

  // The markup the look test measures (tests/test_look_522s5.py): the real control, filtered to a long name.
  await section('markup', async () => {
    const LONG = 'Customer portal and warehouse migration programme 2027';
    const projects = [project('alpha', LONG, 'owner'), project('beta', 'Beta', 'owner')];
    const offered = await boot('#/', { projects, remembered: 'alpha' });
    const filtered = await boot('#/?project=alpha', { projects, remembered: 'alpha' });
    const programs = await boot('#/', { projects: projects.map((p) => ({ ...p, program: true })) });
    const rail = programs.root.all((e) => has(e, 'rail-section') && e.all((c) => has(c, 'nav-link') && c.textContent.startsWith('Programs')).length)[0];
    return { offered: div(offered) ? serialize(div(offered)) : null, filtered: div(filtered) ? serialize(div(filtered)) : null, rail: rail ? serialize(rail) : null };
  });
}
console.log(JSON.stringify(out));
