// kittrial-5bb.597 slice 1: the Agents table and its side panel under Node (tests/web_dom_shim.mjs) against a stubbed
// transport that records every request. Selection, sort and search in the query, whole-row click, Escape from anywhere,
// the arrow keys, roles, urgent expiry, Work & claims, and who is offered which action.
// argv: shim URL, app.js URL, agents.js URL. Prints one JSON object; tests/test_agents_table_597.py asserts on it.
// A thing the page does not have is recorded as null/0/false, never a crash, so a base run fails by assertion.
const [shimUrl, appUrl, agentsUrl] = process.argv.slice(2);
const { Element } = await import(shimUrl);
Element.prototype.showModal = function showModal() { this.open = true; };
Element.prototype.close = function close() { this.open = false; return this.dispatch('close'); };
globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
const scrolls = [];
let selection = '';
globalThis.window = { isSecureContext: false, addEventListener() {}, removeEventListener() {}, scrollY: 0,
  scrollTo(x, y) { scrolls.push([x, y]); this.scrollY = y; }, getSelection: () => ({ toString: () => selection, isCollapsed: !selection }) };
globalThis.getSelection = window.getSelection;

// The shim's document has no events and no queries: a registry, and the dialog queries a page may use.
const docListeners = new Map();
document.visibilityState = 'visible';
document.addEventListener = (type, fn) => { if (!docListeners.has(type)) docListeners.set(type, new Set()); docListeners.get(type).add(fn); };
document.removeEventListener = (type, fn) => { if (docListeners.has(type)) docListeners.get(type).delete(fn); };
const isOpen = (e) => Boolean(e) && (e.open === true || e.attributes.open !== undefined);
const dialogs = () => document.body.all((e) => e.tagName === 'DIALOG');
document.querySelectorAll = (selector) => {
  if (selector === 'dialog') return Array.from(dialogs());
  if (selector === 'dialog[open]') return dialogs().filter(isOpen);
  return Array.from(document.body.querySelectorAll(selector));
};
document.querySelector = (selector) => document.querySelectorAll(selector)[0] || null;
document.getElementById = (id) => document.body.all((e) => e.attributes.id === id)[0] || null;
const keydownListeners = () => (docListeners.get('keydown') || new Set()).size;

// The shim's dispatch does not bubble. This one does, target to document, as a browser does for click and keydown.
function fire(target, type, extra = {}) {
  let stopped = false;
  const event = { type, target, key: undefined, ctrlKey: false, altKey: false, metaKey: false, shiftKey: false, button: 0, defaultPrevented: false, ...extra,
    preventDefault() { this.defaultPrevented = true; }, stopPropagation() { stopped = true; }, stopImmediatePropagation() { stopped = true; } };
  const results = [];
  for (let node = target; node && !stopped; node = node.parentNode) {
    event.currentTarget = node;
    for (const handler of [...((node.listeners || {})[type] || [])]) results.push(handler(event));
  }
  if (!stopped) { event.currentTarget = document; for (const handler of [...(docListeners.get(type) || [])]) results.push(handler(event)); }
  event.done = Promise.all(results);
  return event;
}
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settle = async () => { for (let i = 0; i < 8; i += 1) await pause(5); };
const click = async (target) => { if (!target) return false; const e = fire(target, 'click'); await e.done; await settle(); return true; };
const press = async (target, key, extra = {}) => { const e = fire(target, 'keydown', { key, ...extra }); await settle(); return e.defaultPrevented; };

const NOW = Date.now();
const ago = (hours) => new Date(NOW - hours * 3600 * 1000).toISOString();
const ahead = (hours) => new Date(NOW + hours * 3600 * 1000).toISOString();
const key = (id, extra) => ({ id, revoked: false, working: true, scopes: ['tasks'], created_at: ago(240), last_used: null,
  expires_at: ahead(24 * 20), expires_soon: false, ...extra });
const agent = (id, name, owner, ownerName, credentials, extra = {}) => ({ id, name, owner, owner_display_name: ownerName, actor: id,
  enabled: true, projects: [], coordinates: [], credentials, scopes: ['tasks'], scopes_source: 'set', machine: null, notes: null, claim_limit: 1,
  attention: { state: 'idle', summary: 'Nothing waiting.', counts: { claimable: 0 }, snapshot_truncated: false, own_tasks_truncated: false }, ...extra });
const attention = (state, counts = {}, extra = {}) => ({ state, summary: 'As counted.', counts, snapshot_truncated: false, own_tasks_truncated: false, ...extra });
const mine = (id, name, extra = {}, credentials = null) => agent(id, name, 'usr_admin', 'Admin', credentials || [key(id + '-k')], extra);

let server = {};
let calls = [];
function transport(method, path, headers, body) {
  const [p, query] = path.split('?');
  calls.push({ method, path: p, query: query || '', body });
  let data = { items: [] };
  const id = p.split('/')[3];
  if (p === '/v1/agents' && method === 'GET' && server.refuseList) return Promise.resolve({ status: 422, data: { error: { code: 'refused', message: 'Not now.' } } });
  if (method === 'POST' && /\/credentials$/.test(p)) {                    // slow on purpose: the page changes while it is on its way
    const reply = { status: 201, data: { agent: id, credential: { id: 'new-key', secret: 'not-a-real-secret', scopes: ['read'] } } };
    return new Promise((resolve) => setTimeout(() => resolve(reply), 200));
  }
  if (p === '/v1/agents' && method === 'GET') data = { items: server.items, total: server.items.length, next_cursor: null,
    extend_all_expiring: Boolean(server.extendAll), multiple_owners: new Set(server.items.map((a) => a.owner)).size > 1 };
  else if (/^\/v1\/projects\/[a-z]+\/agents$/.test(p)) data = { items: (server.projectAgents || {})[id] || [] };
  else if (/^\/v1\/agents\/[a-z0-9_]+$/.test(p) && method === 'GET') data = server.items.find((a) => a.id === id) || null;
  else if (/\/release-claims$/.test(p)) data = { planned: [{ project: 'alpha', items: [{ id: 'alpha-1', title: 'A held task' }] }] };
  else if (p === '/v1/scores') data = server.scores || { by_lane: [] };
  // A fresh copy each time, as a network answer is.
  return Promise.resolve({ status: 200, data: JSON.parse(JSON.stringify(data)) });
}

const { createApi } = await import(new URL('./api.js', appUrl).href);
const bulk = await import(new URL('./agentsBulk.js', appUrl).href);
const routes = await import(new URL('./routes.js', appUrl).href);
const view = await import(agentsUrl);
const out = { errors: {} };
async function section(name, fn) { try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 700); } }
const call = (name, ...args) => (typeof bulk[name] === 'function' ? bulk[name](...args) : 'missing: ' + name);

const by = (root, attr, value) => (root ? root.all((e) => e.attributes[attr] !== undefined && (value === undefined || e.attributes[attr] === value)) : []);
const one = (root, attr, value) => by(root, attr, value)[0] || null;
const text = (e) => (e ? e.textContent.trim() : null);
const classes = (e) => (e ? String(e.className || e.attributes.class || '').split(/\s+/).filter(Boolean) : []);
const inputOf = (root, id) => root.all((e) => ['INPUT', 'SELECT', 'TEXTAREA'].includes(e.tagName) && e.attributes.id === id)[0] || null;
const button = (root, label) => (root ? root.all((e) => e.tagName === 'BUTTON' && e.textContent.trim() === label)[0] || null : null);
const labelled = (root, aria) => (root ? root.all((e) => e.tagName === 'BUTTON' && String(e.attributes['aria-label'] || '').startsWith(aria))[0] || null : null);
const summary = (root, label) => (root ? root.all((e) => e.tagName === 'SUMMARY' && e.textContent.trim().startsWith(label))[0] || null : null);
const rowsOf = (page) => page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined);
const ids = (page) => rowsOf(page).map((r) => r.attributes['data-agent']);
const row = (page, id) => rowsOf(page).find((r) => r.attributes['data-agent'] === id) || null;
const cell = (page, id, col) => { const r = row(page, id); return r ? r.all((e) => e.tagName === 'TD' && classes(e).includes(col))[0] || null : null; };
const tableOf = (page) => page.all((e) => e.tagName === 'TABLE' && classes(e).includes('agent-table'))[0] || null;
const panels = (page) => by(page, 'data-agent-panel').map((e) => e.attributes['data-agent-panel']);
const panelOf = (page, id) => one(page, 'data-agent-panel', id);
const opener = (page, id) => one(page, 'data-open-row', id);
const focused = () => (document.activeElement && document.activeElement.attributes ? document.activeElement.attributes['data-open-row'] || document.activeElement.attributes['data-action'] || null : null);
const reads = (path) => calls.filter((c) => c.method === 'GET' && c.path === path).length;
const historyReads = () => calls.filter((c) => /\/history$/.test(c.path)).length;

const ADMIN = { id: 'usr_admin', superuser: true, display_name: 'Admin' };
const PROJECTS = [{ id: 'alpha', name: 'Alpha', role: 'contributor' }, { id: 'beta', name: 'Beta', role: 'contributor' }, { id: 'gamma', name: 'Gamma', role: 'contributor' }];
let renders = 0;
async function open({ me = ADMIN, items = [], query = '', projects = PROJECTS, extendAll = false, projectAgents = {}, scores = null } = {}) {
  server = { items, extendAll, projectAgents, scores };
  calls = []; selection = ''; window.scrollY = 0;
  document.body.replaceChildren();
  document.activeElement = document.body;
  // `writes` is what reaches the query; a write by a render that is not current is dropped, as app.js drops it.
  const token = 'view-' + (renders += 1);
  const ctx = { api: createApi(transport), href: (p) => '#' + p, go() {}, render() {}, refreshProjects: async () => {}, me, projects, projectsRead: true,
    query: new URLSearchParams(query), token, currentView: () => ctx.token, rememberedProject: () => null, onLeave: () => () => {}, writes: [],
    setQuery(params, from) { if (from !== ctx.token) return; ctx.writes.push({ params: { ...params }, at: Date.now() }); ctx.query = new URLSearchParams(params); } };
  const page = await view.list(ctx);
  document.body.appendChild(page);
  await settle();
  return { page, ctx, last: () => (ctx.writes.length ? ctx.writes[ctx.writes.length - 1].params : null) };
}
const choose = async (page, name, value) => {
  const c = page.all((e) => e.tagName === 'SELECT' && e.attributes['data-agent-filter'] === name)[0];
  if (!c) throw new Error('no filter ' + name);
  c.value = value; await fire(c, 'change').done; await settle();
};
const searchBox = (page) => one(page, 'data-filter', 'agents');
const type = (page, value) => { const input = searchBox(page); input.value = value; fire(input, 'input'); return Date.now(); };
const openRow = async (page, id) => { if (!panels(page).includes(id)) await click(opener(page, id)); };

// -- sorting: every header, both ways, the query, a reload -------------------------------------------------------------
const sortable = () => [
  mine('agt_ash', 'Ash', { projects: ['alpha'], machine: 'm-box', last_seen_at: ago(1) }, [key('a1', { expires_at: ahead(240) })]),
  agent('agt_birch', 'Birch', 'usr_cora', 'Cora Lee', [key('b1', { expires_at: ahead(120) }), key('b2', { scopes: ['nudges'], expires_at: ahead(480) })],
    { projects: ['alpha', 'beta'], last_seen_at: ago(5), attention: attention('working') }),
  agent('agt_cedar', 'Cedar', 'usr_zed', 'Zed', [], { attention: attention('error') }),
  mine('agt_dogwood', 'Dogwood', { projects: ['alpha', 'beta', 'gamma'], machine: 'b-box', last_seen_at: ago(2), attention: attention('changes-requested') },
    [key('d1', { expires_at: ahead(480) }), key('d2', { scopes: ['nudges'], expires_at: ahead(481) }), key('d3', { scopes: ['reviews'], expires_at: ahead(482) })]),
];
const short = (page) => ids(page).map((id) => id.replace('agt_', ''));
const ariaOf = (page, column) => { const b = one(page, 'data-sort', column); return b && b.parentNode ? b.parentNode.attributes['aria-sort'] || null : null; };
await section('sorting', async () => {
  const { page, ctx, last } = await open({ items: sortable() });
  out.sorting = { atLoad: { rows: short(page), aria: ariaOf(page, 'expires'), writes: ctx.writes.length }, columns: {} };
  for (const column of ['name', 'owner', 'projects', 'machine', 'seen', 'keys', 'state', 'expires']) {
    const seen = {};
    for (const turn of ['first', 'second']) {
      const before = ctx.writes.length;
      await click(one(page, 'data-sort', column));
      seen[turn] = { rows: short(page), aria: ariaOf(page, column), wrote: ctx.writes.length - before, query: last() };
    }
    out.sorting.columns[column] = seen;
  }
  // Expires twice: ascending again, the default, so the query is bare.
  await click(one(page, 'data-sort', 'name')); await click(one(page, 'data-sort', 'expires'));
  out.sorting.backToDefault = { rows: short(page), query: last() };
  const again = await open({ items: sortable(), query: 'sort=name&dir=descending' });
  out.sorting.reload = { rows: short(again.page), aria: ariaOf(again.page, 'name'), writes: again.ctx.writes.length };
  const bad = await open({ items: sortable(), query: 'sort=constructor&dir=sideways' });
  out.sorting.invalid = { rows: short(bad.page), aria: ariaOf(bad.page, 'expires') };
  out.sorting.reads = reads('/v1/agents');
});

await section('stateRank', async () => {
  // Names run against the rank, so a tie-break by name cannot give this order.
  const states = ['not-awake', 'error', 'changes-requested', 'blocked', 'unknown', 'working', 'waiting-review', 'idle'];
  const items = states.map((s, i) => mine('agt_s' + i, 'Z' + (90 - i), { attention: attention(s) }));
  items.push(mine('agt_off', 'A-disabled', { enabled: false, attention: attention('not-awake') }));
  const order = (list) => bulk.sortAgents([...list].reverse(), 'state').map((a) => (a.enabled === false ? 'disabled' : a.attention.state || a.attention));
  out.stateRank = { order: order(items),
    // Two words for one rank fall back to the name.
    ties: [['not-computed', 'unknown'], ['waiting-integration', 'waiting-review'], ['unknown', 'not-computed'], ['waiting-review', 'waiting-integration']]
      .map(([x, y]) => order([mine('agt_x', 'A', { attention: attention(x) }), mine('agt_y', 'B', { attention: attention(y) })])),
    flat: order([mine('agt_x', 'A', { attention: 'idle' }), mine('agt_y', 'B', { attention: 'feedback' })]) };
});

await section('machineSort', async () => {
  const items = [mine('agt_zulu', 'Zulu', { machine: 'z-box' }), mine('agt_alpha', 'Alpha'),
    agent('agt_bravo', 'Bravo', 'usr_cora', 'Cora Lee', [key('b1')], { machine: 'a-box' })];
  const { page } = await open({ items });
  await click(one(page, 'data-sort', 'machine'));
  const ascending = short(page);
  const shown = ids(page).map((id) => text(cell(page, id, 'col-machine')));
  await click(one(page, 'data-sort', 'machine'));
  out.machineSort = { ascending, shown, descending: short(page), leaked: page.textContent.includes('a-box') };
});

// -- expiry bands and roles --------------------------------------------------------------------------------------------
await section('expiryAndRoles', async () => {
  const soon = (id, warning, extra = {}) => key(id, { expires_soon: true, expiry_warning: warning, expires_at: ahead(48), ...extra });
  const items = [
    mine('agt_urgent', 'Urgent', { projects: ['alpha', 'beta'], coordinates: [{ project: 'alpha', effective: true }] }, [soon('u0', 'warning'), soon('u1', 'urgent', { scopes: ['nudges'] })]),
    mine('agt_warned', 'Warned', { projects: ['alpha'], role: 'reviewer' }, [soon('w1', 'warning'), soon('w0', 'urgent', { working: false })]),
    mine('agt_calm', 'Calm', { projects: ['alpha'] })];
  const { page } = await open({ items });
  const chip = (id) => { const c = one(cell(page, id, 'col-expires'), 'data-expires-soon'); return c && { id: c.attributes['data-expires-soon'], band: c.attributes['data-expiry-warning'] || null,
    crit: classes(c).includes('crit'), warn: classes(c).includes('warn'), text: text(c) }; };
  const role = (id) => { const c = cell(page, id, 'col-projects'); const r = one(c, 'data-agent-role'); return { cell: text(c), role: text(r) }; };
  out.expiry = { urgent: chip('agt_urgent'), warned: chip('agt_warned'), calm: chip('agt_calm') };
  out.roles = { coordinator: role('agt_urgent'), reviewer: role('agt_warned'), worker: role('agt_calm') };
  await choose(page, 'project', 'alpha');
  out.rolesInOneProject = { coordinator: text(cell(page, 'agt_urgent', 'col-projects')), member: text(cell(page, 'agt_calm', 'col-projects')), generic: by(page, 'data-agent-role').length };
});

// -- filters and search in the query, no extra read ----------------------------------------------------------------------
const filterable = () => [
  mine('agt_heron', 'Heron', { tool: 'VS Code', projects: ['alpha'], coordinates: [{ project: 'alpha', effective: true }], last_seen_at: ago(0.05), attention: attention('blocked') }),
  mine('agt_hawk', 'Hawk', { tool: 'VS Code', projects: ['alpha'], coordinates: [{ project: 'alpha', effective: true }], last_seen_at: ago(0.05), attention: attention('blocked') }),
  agent('agt_kite', 'Kite', 'usr_cora', 'Cora Lee', [key('k1')], { tool: 'Claude Code', projects: ['alpha', 'beta'], last_seen_at: ago(9), attention: attention('working') }),
  mine('agt_lark', 'Lark', { projects: ['beta'] })];
await section('filters', async () => {
  const { page, ctx, last } = await open({ items: filterable() });
  const f = out.filters = { writesAtLoad: ctx.writes.length, each: {} };
  await click(one(page, 'data-sort', 'name'));
  for (const [name, value] of [['project', 'alpha'], ['role', 'coordinator'], ['online', 'online'], ['kind', 'VS Code'], ['status', 'blocked']]) {
    const before = ctx.writes.length;
    await choose(page, name, value);
    f.each[name] = { rows: short(page), wrote: ctx.writes.length - before, query: last() };
  }
  // The search: rows at once; nothing written within the 250 ms; then one write for the whole word.
  const before = ctx.writes.length;
  type(page, 'h'); await pause(20); type(page, 'he');
  await pause(20); const typedAt = type(page, ' her ');
  f.typing = { rows: short(page), wroteAtOnce: ctx.writes.length - before };
  await pause(120);
  f.typing.wroteEarly = ctx.writes.slice(before).filter((w) => w.at - typedAt < 240).length;
  await pause(400);
  f.typing.wrote = ctx.writes.length - before;
  f.typing.waitedEnough = ctx.writes.length > before && ctx.writes[before].at - typedAt >= 240;
  f.typing.query = last();
  f.reads = { agents: reads('/v1/agents'), others: calls.filter((c) => c.method === 'GET' && !['/v1/agents', '/v1/scores', '/v1/accounts'].includes(c.path)).map((c) => c.path) };
  // Show all: one write, everything but the sort cleared, the box too.
  const b2 = ctx.writes.length;
  await click(one(page, 'data-action', 'show-all'));
  f.showAll = { rows: short(page), wrote: ctx.writes.length - b2, query: last(), box: searchBox(page).value };
  await pause(320);
  f.showAll.later = ctx.writes.length - b2;
  // The count line's own clear of the search writes at once too.
  type(page, 'lark'); await pause(400);
  const clear = one(one(page, 'data-agent-pages', 'top'), 'data-action', 'clear-narrowing');
  const b3 = ctx.writes.length;
  await click(clear);
  f.clearSearch = { rows: short(page), wrote: ctx.writes.length - b3, hasQ: Boolean(last() && 'q' in last()), box: searchBox(page).value };
  const again = await open({ items: filterable(), query: 'project=alpha&role=coordinator&online=online&kind=VS+Code&status=blocked&q=her' });
  f.reload = { rows: short(again.page), box: searchBox(again.page).value, writes: again.ctx.writes.length };
  const owner = await open({ items: filterable() });
  await choose(owner.page, 'owner', 'usr_cora');
  f.owner = { rows: short(owner.page), query: owner.last() };
  const blank = await open({ items: filterable() });
  type(blank.page, '   '); await pause(400);
  f.blank = { rows: short(blank.page).length, hasQ: blank.ctx.writes.some((w) => 'q' in w.params) };
  // A page already left writes nothing, however late its timer.
  const left = await open({ items: filterable() });
  type(left.page, 'kite'); left.ctx.token = 'elsewhere'; await pause(400);
  f.leftWrites = left.ctx.writes.length;
  f.keys = view.AGENT_FILTER_KEYS; f.switchKeys = routes.SWITCH_FILTER_KEYS || null; f.debounce = bulk.SEARCH_QUERY_MS === undefined ? null : bulk.SEARCH_QUERY_MS;
});

// -- a click anywhere on a row -----------------------------------------------------------------------------------------
const three = () => [mine('agt_one', 'One', { projects: ['alpha'], last_seen_at: ago(3) }), mine('agt_two', 'Two', { projects: ['alpha'], last_seen_at: ago(3) }), mine('agt_three', 'Three', { projects: ['beta'], last_seen_at: ago(3) })];
const mark = (page, id) => { const r = row(page, id); return { open: classes(r).includes('open'), current: r.attributes['aria-current'] || null, expanded: opener(page, id).attributes['aria-expanded'] }; };
await section('rowClick', async () => {
  const { page, ctx, last } = await open({ items: three() });
  const table0 = tableOf(page); const count0 = table0.all((e) => e.tagName === 'TR').length;
  const same = () => tableOf(page) === table0 && table0.all((e) => e.tagName === 'TR').length === count0;
  const o = out.rowClick = {};
  const box = one(page, 'data-select', 'agt_two');
  await click(box);
  o.checkbox = panels(page);
  selection = 'some words';
  await click(cell(page, 'agt_two', 'col-owner'));
  o.whileSelecting = panels(page);
  selection = '';
  const b0 = ctx.writes.length;
  await click(cell(page, 'agt_two', 'col-owner'));
  o.first = { panels: panels(page), mark: mark(page, 'agt_two'), wrote: ctx.writes.length - b0, query: last(), same: same(), focus: focused() };
  // An element that is not a control, inside a cell, is the row too.
  const time = (cell(page, 'agt_three', 'col-seen') || page).all((e) => e.tagName === 'TIME')[0];
  await click(time);
  o.second = { panels: panels(page), mark: mark(page, 'agt_three'), before: mark(page, 'agt_two'), query: last(), same: same() };
  await click(cell(page, 'agt_three', 'col-owner'));
  o.again = { panels: panels(page), hasAgent: Boolean(last() && 'agent' in last()), same: same(), mark: mark(page, 'agt_three') };
  // The name button acts once, not once for itself and once for its row.
  await click(opener(page, 'agt_one'));
  o.button = { panels: panels(page), query: last() };
});

// -- the open agent in the query -----------------------------------------------------------------------------------------
await section('selection', async () => {
  const s = out.selection = {};
  const { page, ctx, last } = await open({ items: three(), query: 'agent=agt_two' });
  s.atLoad = { panels: panels(page), history: historyReads(), writes: ctx.writes.length, panelFocused: focused() === 'close-panel',
    mark: mark(page, 'agt_two') };
  await choose(page, 'project', 'alpha');
  s.filtered = { panels: panels(page), query: last() };
  await click(one(page, 'data-action', 'close-panel'));
  s.closed = { panels: panels(page), query: last() };
  const lost = await open({ items: three(), query: 'agent=agt_does_not_exist' });
  s.unknown = { panels: panels(lost.page), rows: ids(lost.page).length, named: lost.page.textContent.includes('agt_does_not_exist'),
    alerts: by(lost.page, 'role', 'alert').filter((e) => !e.hidden).length, notFound: /not found|no such|unknown agent/i.test(lost.page.textContent), history: historyReads() };
  await choose(lost.page, 'project', 'alpha');
  s.unknownThenFilter = lost.last();
});

await section('hidden', async () => {
  const { page, last } = await open({ items: three(), query: 'agent=agt_three' });
  const note = () => { const n = one(page, 'data-hidden-by-filter'); return n ? { hidden: Boolean(n.hidden), text: text(n) } : null; };
  const aside = panelOf(page, 'agt_three');
  const h = out.hidden = { before: note() };
  await choose(page, 'project', 'alpha');
  h.filtered = { panels: panels(page), note: note(), query: last(), samePanel: Boolean(aside) && panelOf(page, 'agt_three') === aside, rows: short(page).sort() };
  await choose(page, 'project', 'all');
  h.shown = { note: note(), samePanel: Boolean(aside) && panelOf(page, 'agt_three') === aside };
  type(page, 'one'); await settle();
  h.searched = { panels: panels(page), note: note() };
  // Its row is not there to take the focus back: the search box does, never the bare page.
  await press(document.body, 'Escape');
  h.closed = { panels: panels(page), focus: document.activeElement && document.activeElement.attributes ? document.activeElement.attributes['data-filter'] || null : null };
});

// -- Escape from anywhere, never under a dialog ------------------------------------------------------------------------------
await section('escape', async () => {
  const e = out.escape = {};
  await open({ items: three() });
  const { page, ctx, last } = await open({ items: three() });
  e.listeners = keydownListeners();
  window.scrollY = 640;
  await openRow(page, 'agt_two');
  window.scrollY = 9999;
  opener(page, 'agt_one').focus();
  await press(opener(page, 'agt_one'), 'Escape');
  e.fromTheTable = { panels: panels(page), hasAgent: Boolean(last() && 'agent' in last()), scroll: scrolls.slice(-1)[0] || null, focus: focused() };
  const writes = ctx.writes.length;
  await press(document.body, 'Escape');
  e.nothingOpen = { panels: panels(page), wrote: ctx.writes.length - writes };
  // The page's own confirm dialog is on top: Escape is the dialog's.
  await openRow(page, 'agt_two');
  const revoke = labelled(panelOf(page, 'agt_two'), 'Revoke credential');
  const asked = fire(revoke, 'click');
  await settle();
  e.confirmOpen = dialogs().filter(isOpen).length;
  await press(document.body, 'Escape');
  e.underConfirm = panels(page);
  await fire(button(dialogs()[0], 'Cancel'), 'click').done; await asked.done; await settle();
  const other = document.createElement('dialog'); other.setAttribute('open', ''); document.body.appendChild(other);
  await press(document.body, 'Escape');
  e.underAttributeDialog = panels(page);
  other.remove();
  await press(document.body, 'Escape');
  e.afterDialogs = panels(page);
  await openRow(page, 'agt_two');
  ctx.token = 'elsewhere';
  await press(document.body, 'Escape');
  e.afterLeaving = { panels: panels(page), listeners: keydownListeners() };
});

// -- the arrow keys move the focus only ------------------------------------------------------------------------------------------
await section('keyboard', async () => {
  const { page, ctx } = await open({ items: three() });
  const order = ids(page); const at = () => order.indexOf(focused());
  const k = out.keyboard = { steps: [], prevented: [] };
  opener(page, order[0]).focus();
  for (const name of ['ArrowDown', 'End', 'ArrowDown', 'Home', 'ArrowUp']) {
    k.prevented.push(await press(document.activeElement, name)); k.steps.push([name, at()]);
  }
  await press(document.activeElement, 'ArrowDown', { ctrlKey: true }); k.withCtrl = at();
  const box = one(page, 'data-select', order[1]); box.focus();
  await press(box, 'ArrowDown'); k.fromCheckbox = document.activeElement === box;
  k.moving = { history: historyReads(), panels: panels(page).length, writes: ctx.writes.length };
  await click(opener(page, order[1]));
  k.opened = { panels: panels(page).map((id) => order.indexOf(id)), history: historyReads() };
  k.rowTarget = [['ArrowDown', 0, 3], ['ArrowDown', 2, 3], ['ArrowUp', 0, 3], ['ArrowUp', 2, 3], ['Home', 2, 3], ['End', 0, 3], ['Enter', 1, 3], ['a', 1, 3]].map((a) => call('rowTarget', ...a));
});

// -- what the panel holds --------------------------------------------------------------------------------------------------------
await section('panel', async () => {
  const counts = { claimed: 2, in_progress: 1, blocked: 0, changes_requested: 0, awaiting_review: 3, awaiting_integration: 0, claimable: 4, comment_attention: 0, actionable: 9, newer_activity: 7 };
  const secret = [{ id: 'alpha-7', task_id: 'alpha-7', project_id: 'alpha', title: 'A secret title', text: 'A secret title' }];
  const full = () => mine('agt_full', 'Full', { projects: ['alpha'], claim_limit: 3, machine: 'desk-one', notes: 'wake by ping', working_directory: '/srv/agents/full',
    attention: attention('working', counts, { actions: secret, own_tasks_truncated: true }) },
  [key('f1', { created_at: ago(10), expires_soon: true, expiry_warning: 'warning', expires_at: ahead(48) }), key('f0', { created_at: ago(900), working: false, expires_at: ago(5) })]);
  const claims = (page, id) => { const c = one(page, 'data-panel-claims', id); return c && { tag: c.tagName,
    counts: by(c, 'data-claim-count').map((e) => [e.attributes['data-claim-count'], (/\d+/.exec(e.textContent) || [null])[0]]),
    none: by(c, 'data-claims-none').length, limit: text(one(c, 'data-claim-limit')), truncated: by(c, 'data-claims-truncated').filter((e) => !e.hidden).length,
    leaks: /alpha-7|secret title/i.test(c.textContent) || c.all((e) => Object.values(e.attributes).some((v) => /alpha-7|secret title/i.test(String(v)))).length > 0 }; };
  const contents = (page, id) => { const p = panelOf(page, id); const folderRow = p ? p.all((e) => classes(e).includes('resume-label') && text(e) === 'Folder').length : null; return p && {
    resume: Boolean(labelled(p, 'Copy the resume prompt')), extend: by(p, 'data-extend').length, revoke: Boolean(labelled(p, 'Revoke credential')), issue: Boolean(button(p, 'Save and issue a new secret')),
    oldKeys: Boolean(one(p, 'data-action', 'revoke-old-keys')), notes: text(one(p, 'data-machine-notes')), machineField: Boolean(inputOf(p, 'mc-' + id)), notesField: Boolean(inputOf(p, 'nt-' + id)),
    folderField: Boolean(inputOf(p, 'wd-' + id)), folderRow, folder: text(p.all((e) => e.tagName === 'CODE' && classes(e).includes('path'))[0]), scopesOpen: isOpen(one(p, 'data-panel', 'agent-scopes')) }; };
  const p = out.panel = {};
  const own = await open({ items: [full()] });
  await openRow(own.page, 'agt_full');
  p.own = contents(own.page, 'agt_full'); p.claims = claims(own.page, 'agt_full');
  const only = async (extra) => { const { page } = await open({ items: [mine('agt_x', 'X', extra)] }); await openRow(page, 'agt_x'); return { claims: claims(page, 'agt_x'), contents: contents(page, 'agt_x') }; };
  p.idle = (await only({ claim_limit: 1 })).claims;
  p.snapshotTruncated = (await only({ attention: attention('unknown', { claimable: 1 }, { snapshot_truncated: true }) })).claims;
  // Inside `counts` these keys mean nothing: the service sends them beside it.
  p.truncatedInCounts = (await only({ attention: attention('idle', { claimable: 1, own_tasks_truncated: true, snapshot_truncated: true }) })).claims;
  p.oneKeySoon = (await only({ credentials: [key('s1', { expires_soon: true, expiry_warning: 'warning', expires_at: ahead(48) })] })).contents;
  p.oneKeyCalm = (await only({})).contents;
  const theirs = { ...full(), id: 'agt_full', owner: 'usr_cora', owner_display_name: 'Cora Lee' };
  const su = await open({ items: [theirs] });
  await openRow(su.page, 'agt_full');
  p.superuserOther = contents(su.page, 'agt_full'); p.superuserSees = /desk-one|wake by ping/.test(su.page.textContent);
  const { working_directory: _gone, ...hiddenDir } = theirs;
  const member = await open({ me: { id: 'usr_mo', superuser: false, display_name: 'Mo' }, items: [{ ...hiddenDir, working_directory_hidden: true }] });
  await openRow(member.page, 'agt_full');
  p.hiddenFolder = contents(member.page, 'agt_full');
});

// -- the access matrix: what each viewer is offered, on one agent (agt_target, owned by usr_olive, in Alpha) ------------------------
const target = (extra = {}) => agent('agt_target', 'Target', 'usr_olive', 'Olive', [key('t1', { created_at: ago(10), expires_soon: true, expiry_warning: 'warning', expires_at: ahead(48) }),
  key('t0', { created_at: ago(900), working: false, expires_at: ago(5) })], { projects: ['alpha'], machine: 'olive-box', notes: 'on her desk', working_directory: '/home/olive/target', owner_grantable_projects: ['alpha', 'beta'], ...extra });
const VIEWERS = {
  owner: { me: { id: 'usr_olive', superuser: false, display_name: 'Olive' }, role: 'contributor' },
  superuser_own: { me: { id: 'usr_olive', superuser: true, display_name: 'Olive' }, role: 'superuser' },
  superuser_other: { me: { id: 'usr_sue', superuser: true, display_name: 'Sue' }, role: 'superuser' },
  project_owner: { me: { id: 'usr_pat', superuser: false, display_name: 'Pat' }, role: 'owner' },
  coordinator: { me: { id: 'usr_cole', superuser: false, display_name: 'Cole' }, role: 'coordinator' },
  member: { me: { id: 'usr_mo', superuser: false, display_name: 'Mo' }, role: 'contributor' },
};
async function matrix(who) {
  const projects = [{ id: 'alpha', name: 'Alpha', role: who.role }, { id: 'beta', name: 'Beta', role: who.role }];
  // The list as the service answers it: a person's own agents; a superuser, every agent. Each viewer has one of their own.
  const own = agent('agt_own', 'Own', who.me.id, who.me.display_name, [key('o1')], { projects: ['alpha'] });
  const roster = (extra) => { const t = target(extra); return (who.me.superuser || t.owner === who.me.id ? [own, t] : [own]); };
  const at = (extra, query = '', more = {}) => open({ me: who.me, items: roster(extra), projects, query, extendAll: true, projectAgents: { alpha: [own, target()] }, ...more });
  const id = 'agt_target'; const a = {};
  const { page } = await at();
  a['row in the table'] = Boolean(row(page, id));
  const tick = one(page, 'data-select', id);
  a['tick for a bulk action'] = Boolean(tick);
  if (tick) { tick.checked = true; await fire(tick, 'change').done; await settle(); }
  const enabled = (e) => Boolean(e) && !e.disabled;
  a['extend selected'] = Boolean(tick) && enabled(one(page, 'data-action', 'extend-selected'));
  a['extend all expiring'] = enabled(one(page, 'data-action', 'extend-all-expiring'));
  if (opener(page, id)) await openRow(page, id);
  const p = panelOf(page, id);
  a['copy the account and agent IDs'] = Boolean(one(p, 'data-copy-id', id)) && Boolean(one(p, 'data-copy-id', 'usr_olive'));
  a['copy the resume prompt'] = Boolean(labelled(p, 'Copy the resume prompt'));
  a['see and copy the folder'] = Boolean(p) && p.textContent.includes('/home/olive/target');
  a['see machine and notes'] = Boolean(p) && p.textContent.includes('olive-box') && p.textContent.includes('on her desk');
  a['set up folder'] = Boolean(button(p, 'Set up folder'));
  a['revoke old keys'] = Boolean(one(p, 'data-action', 'revoke-old-keys'));
  a['change claim limit'] = Boolean(p) && Boolean(inputOf(p, 'cl-' + id));
  a['change folder'] = Boolean(p) && Boolean(inputOf(p, 'wd-' + id));
  a['change machine'] = Boolean(p) && Boolean(inputOf(p, 'mc-' + id));
  a['change notes'] = Boolean(p) && Boolean(inputOf(p, 'nt-' + id));
  a['change projects'] = Boolean(button(p, 'Save projects'));
  a['extend one key'] = by(p, 'data-extend').length > 0;
  a['revoke one key'] = Boolean(labelled(p, 'Revoke credential'));
  a['narrow scopes and issue a secret'] = Boolean(button(p, 'Save and issue a new secret'));
  const wider = p && inputOf(p, `sc-${id}-records`);
  a['widen scopes'] = Boolean(wider) && !wider.disabled;
  a['disable'] = Boolean(one(p, 'data-action', 'disable-agent'));
  a['history'] = Boolean(one(p, 'data-agent-history')) && reads(`/v1/agents/${id}/history`) === 1;
  // Scopes nobody confirmed: only the agent's own account may.
  const inferred = await at({ scopes_source: 'inferred' });
  if (opener(inferred.page, id)) await openRow(inferred.page, id);
  a['confirm inferred scopes'] = Boolean(button(panelOf(inferred.page, id), 'Save and issue a new secret'));
  const off = await at({ enabled: false });
  if (opener(off.page, id)) await openRow(off.page, id);
  a['enable'] = Boolean(one(panelOf(off.page, id), 'data-action', 'enable-agent'));
  const check = one(panelOf(off.page, id), 'data-action', 'check-claims');
  a['check open claims'] = Boolean(check);
  if (check) await click(check);
  a['release claims'] = Boolean(one(panelOf(off.page, id), 'data-action', 'release-claims'));
  a['keep claims'] = Boolean(one(panelOf(off.page, id), 'data-action', 'decline-release'));
  const outside = await at({}, 'project=beta&notin=1');
  a['add to a project'] = Boolean(one(one(outside.page, 'data-not-in', id), 'data-action', 'add-to-project'));
  a['told whom to ask to add it'] = Boolean(one(outside.page, 'data-ask', id));
  const inside = await at({}, 'project=alpha');
  const narrow = one(one(inside.page, 'data-panel', 'agents-in-project'), 'data-project-agent', id);
  a['read-only row under other people'] = Boolean(narrow) && narrow.parentNode.all((e) => ['BUTTON', 'INPUT', 'SELECT', 'A'].includes(e.tagName)).length === 0;
  const w = {};
  w['add an agent'] = Boolean(one(page, 'data-next-action', 'add-agent')) && Boolean(inputOf(page, 'a-name'));
  w['choose the owner of a new agent'] = Boolean(inputOf(page, 'a-owner'));
  w['audit inferred or unknown scopes'] = Boolean(one(page, 'data-filter', 'unconfirmed-scopes'));
  w['mine, all or one owner'] = Boolean(one(page, 'data-mine-filter'));
  w['filter by project, online, tool and status'] = ['project', 'online', 'kind', 'status'].every((n) => Boolean(one(page, 'data-agent-filter', n)));
  w['role here, with one project'] = !one(page, 'data-agent-filter', 'role') && Boolean(one(inside.page, 'data-agent-filter', 'role'));
  w['search'] = Boolean(searchBox(page));
  w["read the project's own agents list"] = reads('/v1/projects/alpha/agents') === 1;
  return { agent: a, page: w };
}
await section('access', async () => { const got = {}; for (const [name, who] of Object.entries(VIEWERS)) got[name] = await matrix(who); out.access = got; });

// -- what .637 and .650.4 put on this page stays ----------------------------------------------------------------------------------------
await section('kept', async () => {
  const items = [mine('agt_target', 'Target', { attention: attention('not-awake'), wake: { wake_state: 'not-awake', wake_reason: 'no wake lane', not_awake_since: ago(4) } }), mine('agt_plain', 'Plain')];
  const scores = { by_lane: [{ actor: 'agt_target', rounds: { mean_rounds: 1.5, tasks_approved: 3 }, honest_totals: { claims_held: 5, claims_did_not_match: 1 }, stalls: { own_move_stalls_total: 2 } }] };
  const { page } = await open({ items, scores });
  const score = (id) => { const s = one(row(page, id), 'data-agent-score'); return s ? { hidden: Boolean(s.hidden), text: text(s) } : null; };
  const k = out.kept = { state: text(cell(page, 'agt_target', 'col-state')), score: score('agt_target'), unscored: score('agt_plain') };
  await click(one(page, 'data-sort', 'name'));
  k.scoreAfterSort = score('agt_target'); k.scoreReads = reads('/v1/scores');
  await openRow(page, 'agt_target');
  const banner = panelOf(page, 'agt_target').all((e) => classes(e).includes('banner') && classes(e).includes('crit') && e.textContent.includes('Not awake'))[0];
  k.banner = text(banner);
});

// -- thirty agents, a hundred agents: one read ------------------------------------------------------------------------------------------------
await section('scale', async () => {
  out.scale = {};
  for (const n of [30, 100]) {
    const items = Array.from({ length: n }, (_, i) => mine('agt_n' + i, 'Agent ' + String(i).padStart(3, '0'), { projects: [i % 2 ? 'alpha' : 'beta'] }));
    const { page } = await open({ items });
    const perAgent = () => calls.filter((c) => /^\/v1\/agents\/./.test(c.path)).length;
    const got = out.scale[n] = { queries: calls.filter((c) => c.path === '/v1/agents').map((c) => Object.fromEntries(new URLSearchParams(c.query))), rows: ids(page).length, perAgent: perAgent() };
    const total = calls.length;
    await click(one(page, 'data-sort', 'name'));
    await choose(page, 'project', 'alpha');
    type(page, 'Agent 01'); await pause(320);
    got.narrowed = ids(page).length;
    got.more = calls.length - total;
  }
});
await section('scrollKept', async () => {
  const items = Array.from({ length: 30 }, (_, i) => mine('agt_n' + i, 'Agent ' + i));
  const { page } = await open({ items });
  const wrap = () => page.all((e) => classes(e).includes('agent-table-wrap'))[0] || null;
  const first = wrap(); first.scrollTop = 420;
  const tick = one(page, 'data-select', 'agt_n9'); tick.checked = true; await fire(tick, 'change').done; await settle();
  out.scrollKept = { top: wrap().scrollTop === undefined ? null : wrap().scrollTop, tableWrap: classes(wrap()).includes('table-wrap') };
});

// -- a read that fails while a panel is open: the agent is kept for the read that works ---------------------------------------
await section('failedRead', async () => {
  const { page, ctx, last } = await open({ items: three() });
  await openRow(page, 'agt_two');
  const audit = one(page, 'data-filter', 'unconfirmed-scopes');
  server.refuseList = true;
  audit.checked = true; await fire(audit, 'change').done; await settle();
  const before = ctx.writes.length; const scrolled = scrolls.length;
  const f = out.failedRead = { panels: panels(page), rows: ids(page).length };
  await press(document.body, 'Escape');
  f.escape = { wrote: ctx.writes.length - before, scrolled: scrolls.length - scrolled };
  server.refuseList = false;
  audit.checked = false; await fire(audit, 'change').done; await settle();
  f.again = { panels: panels(page), query: last() };
});

// -- a one-time secret on its way is shown although the page's own query changed meanwhile -------------------------------------
await section('secret', async () => {
  out.secret = {};
  const change = {
    close: (page) => press(document.body, 'Escape'),
    sort: (page) => click(one(page, 'data-sort', 'name')),
    filter: (page) => choose(page, 'project', 'alpha'),
    leave: (page, ctx) => { ctx.token = 'another-view'; location.hash = '#/projects'; },
  };
  for (const [name, act] of Object.entries(change)) {
    location.hash = '#/agents';
    // Taken off one by one: the shim's replaceChildren leaves the old toast holder believing it is still on the page.
    for (const child of Array.from(document.body.children)) child.remove();
    const { page, ctx } = await open({ items: three() });
    const write = ctx.setQuery;
    ctx.setQuery = (params, from) => { write(params, from); if (from === ctx.token) { const q = new URLSearchParams(params).toString(); location.hash = '#/agents' + (q ? '?' + q : ''); } };
    await openRow(page, 'agt_two');
    const form = button(panelOf(page, 'agt_two'), 'Save and issue a new secret');
    let host = form; while (host && host.tagName !== 'FORM') host = host.parentNode;
    const done = fire(host, 'submit').done.catch((error) => String(error));
    await settle();
    const confirm = button(dialogs().slice(-1)[0], 'Issue new secret');
    await click(confirm);
    for (const d of dialogs()) d.remove();
    await pause(40);
    const posted = calls.filter((c) => c.method === 'POST' && /\/credentials$/.test(c.path)).length;
    await act(page, ctx);
    await done; await settle();
    const said = document.body.textContent;
    out.secret[name] = { posted, issued: said.includes('New secret issued') && !said.includes('New secret issued for'), left: said.includes('but you left Agents') };
  }
  location.hash = '';
});

// -- the pure parts ----------------------------------------------------------------------------------------------------------------------------
await section('pure', async () => {
  const base = { filters: {}, search: '', sort: { column: 'expires', direction: 'ascending' }, agent: null };
  const sort = (q) => call('readAgentSort', new URLSearchParams(q));
  out.pure = { bare: call('agentsPageQuery', base),
    full: call('agentsPageQuery', { filters: { project: 'alpha', status: 'blocked' }, search: ' her ', sort: { column: 'name', direction: 'ascending' }, agent: 'agt_one' }),
    down: call('agentsPageQuery', { ...base, sort: { column: 'expires', direction: 'descending' } }), blank: call('agentsPageQuery', { ...base, search: '  ' }),
    sorts: [sort(''), sort('sort=name&dir=descending'), sort('sort=name'), sort('sort=constructor&dir=descending'), sort('sort=name&dir=up')] };
});

process.stdout.write(JSON.stringify(out) + '\n', () => process.exit(0));
