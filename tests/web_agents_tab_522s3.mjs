// kittrial-5bb.522 slice 3: My agents becomes the Agents tab, with view filters in the query, the "Showing" line, a
// project owner's read-only rows of other people's agents, and "include my agents not in <project>".
// Runs web/js/views/agents.js, web/js/views/project.js, web/js/app.js and web/js/routes.js under Node with
// tests/web_dom_shim.mjs against a stubbed transport that records every request.
//
// argv: shim URL, app.js URL, agents.js URL, project.js URL, routes.js URL.
// Prints one JSON object of observations; tests/test_agents_tab_522s3.py asserts on it.
const [shimUrl, appUrl, agentsUrl, projectUrl, routesUrl] = process.argv.slice(2);
await import(shimUrl);
globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
const listeners = {};
globalThis.window = { isSecureContext: false, addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); }, scrollTo() {} };
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settle = () => pause(30);

const NOW = Date.now();
const ago = (minutes) => new Date(NOW - minutes * 60 * 1000).toISOString();
const PROJECTS = [
  { id: 'alpha', name: 'Alpha', role: 'owner', can_coordinate: true, usable: true, archived: false },
  { id: 'beta', name: 'Beta', role: 'contributor', can_coordinate: false, usable: true, archived: false },
  { id: 'iota', name: 'Iota', role: 'coordinator', can_coordinate: true, usable: true, archived: true },
  { id: 'gamma', name: 'Gamma', role: 'coordinator', can_coordinate: true, usable: false, archived: false },
  { id: 'delta', name: 'Delta', role: 'coordinator', can_coordinate: true, usable: true, archived: false },
];
const agent = (id, name, owner, ownerName, projects, extra = {}) => ({ id, name, display_name: name, owner, owner_display_name: ownerName,
  enabled: true, projects, coordinates: [], credentials: [], scopes: ['tasks'], scopes_source: 'set', attention: { state: 'idle', counts: { claimable: 0 } }, ...extra });
const ALEX = [
  agent('agt_heron', 'Heron', 'usr_alex', 'Alex', ['alpha', 'beta'], { coordinates: [{ project: 'alpha', effective: true }], last_seen_at: ago(2) }),
  agent('agt_egret', 'Egret', 'usr_alex', 'Alex', ['beta'], { last_seen_at: ago(60) }),
  agent('agt_lark', 'Lark', 'usr_alex', 'Alex', []),
];
const CORA = [agent('agt_plover', 'Plover', 'usr_cora', 'Cora Lee', ['beta'], { last_seen_at: ago(3) })];
// The project's own list (owners only): narrower rows, with `coordinator` for THIS project.
const ALPHA_ROWS = [
  { id: 'agt_heron', name: 'Heron', owner: 'usr_alex', owner_display_name: 'Alex', enabled: true, last_seen_at: ago(2), coordinator: { effective: true }, release: null, credentials: [] },
  { id: 'agt_kite', name: 'Kite', owner: 'usr_cora', owner_display_name: 'Cora Lee', enabled: true, last_seen_at: ago(5), coordinator: { effective: true }, release: null, credentials: [] },
  { id: 'agt_finch', name: 'Finch', owner: 'usr_cora', owner_display_name: 'Cora Lee', enabled: true, coordinator: null, release: null, credentials: [] },
];

let calls = [];
let superuser = false;
function transport(method, path, _headers, body) {
  const [p] = path.split('?');
  calls.push([method, p, body ? JSON.parse(body) : null]);
  let data = { items: [] };
  if (p === '/v1/sessions/current') data = { user: { id: superuser ? 'usr_admin' : 'usr_alex', username: superuser ? 'admin' : 'alex', display_name: superuser ? 'Admin' : 'Alex', superuser }, csrf_token: 'tok' };
  else if (p === '/v1/projects') data = { items: PROJECTS };
  else if (p === '/v1/agents' && method === 'GET') { const items = superuser ? ALEX.concat(CORA) : ALEX; data = { items, total: items.length, next_cursor: null }; }
  else if (p === '/v1/projects/alpha/agents') data = { project: 'alpha', items: ALPHA_ROWS, total: ALPHA_ROWS.length };
  else if (/^\/v1\/projects\/[a-z]+\/agents$/.test(p)) data = { items: [] };
  else if (/^\/v1\/agents\/agt_[a-z]+$/.test(p) && method === 'PATCH') data = { ...ALEX.find((a) => p.endsWith(a.id)), ...(body ? JSON.parse(body) : {}) };
  else if (/^\/v1\/projects\/[a-z]+$/.test(p)) data = PROJECTS.find((x) => x.id === p.split('/')[3]) || null;
  else if (/\/coordination$/.test(p)) data = { people: [], agents: [], web_rules: [], host_rules: { state: 'unknown', rules: [] } };
  else if (/\/claiming$/.test(p)) data = { claiming: 'open' };
  return Promise.resolve({ status: 200, data });
}

const { createApi } = await import(new URL('./api.js', appUrl).href);
const view = await import(agentsUrl);
const project = await import(projectUrl);
const routes = await import(routesUrl);
const out = {};
out.errors = {};
// Each section records its own failure, so one missing control fails only its own tests (failing first on base).
async function section(name, fn) { try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 400); } }

// kittrial-5bb.630: agents are table rows; the name is the row's open button (`button[data-open-row]`), sorted by name.
// The old card order (last seen) is not part of what these tests protect (which agents a filter shows), and the table's
// default order is now soonest credential expiry then name, so the lists are compared sorted.
const names = (page) => page.all((e) => e.tagName === 'BUTTON' && e.attributes['data-open-row'] !== undefined).map((b) => b.textContent).sort();
// kittrial-5bb.630 J2: the old card content (in-project line, settings forms) lives in the agent's side panel, one
// agent at a time; open each row's panel in turn (its name button) and read it there.
async function openPanel(page, id) {
  const b = page.all((e) => e.tagName === 'BUTTON' && e.attributes['data-open-row'] === id)[0];
  if (b.attributes['aria-expanded'] !== 'true') { await b.dispatch('click'); await settle(); }
  return page.all((e) => e.attributes['data-agent-panel'] === id)[0];
}
async function eachPanel(page, fn) {
  for (const b of page.all((e) => e.tagName === 'BUTTON' && e.attributes['data-open-row'] !== undefined)) {
    const id = b.attributes['data-open-row'];
    await fn(await openPanel(page, id), id);
  }
}
const title = (page) => (page.all((e) => e.tagName === 'H1')[0] || { textContent: null }).textContent;
const showing = (page) => { const p = page.all((e) => e.attributes['data-showing'] !== undefined)[0]; return p ? p.textContent : null; };
const control = (page, key) => page.all((e) => e.attributes['data-agent-filter'] === key)[0] || null;
const byAction = (page, action) => page.all((e) => e.attributes['data-action'] === action);
async function choose(page, key, value) {
  const c = control(page, key);
  if (!c) return false;
  if (c.tagName === 'INPUT') c.checked = Boolean(value); else c.value = value;
  await c.dispatch('change');
  await settle();
  return true;
}
function ctxFor({ query = '', remembered = null, su = false } = {}) {
  superuser = su;
  const writes = [];
  const ctx = { api: createApi(transport), href: (path) => '#' + path, go() {}, render() {}, refreshProjects: async () => {},
    me: su ? { id: 'usr_admin', superuser: true } : { id: 'usr_alex', superuser: false },
    projects: su ? PROJECTS.map((p) => (p.id === 'alpha' ? { ...p, role: 'superuser' } : p)) : PROJECTS,
    query: new URLSearchParams(query), currentView: () => 'view-1', rememberedProject: () => remembered,
    setQuery(params, token) { writes.push({ params: { ...params }, token }); ctx.query = new URLSearchParams(params); } };
  return { ctx, writes };
}
async function open(opts) {
  const { ctx, writes } = ctxFor(opts);
  calls = [];
  const page = await view.list(ctx);
  await settle(); await settle();
  return { page, ctx, writes };
}
const reads = () => calls.filter(([m]) => m === 'GET').map(([m, p]) => m + ' ' + p);

// -- R1: the head and the route --------------------------------------------------------------------------------
await section('s1', async () => {
  const { page } = await open();
  out.title = title(page);
  out.lede = (page.all((e) => e.tagName === 'P' && /One line per agent/.test(e.textContent))[0] || { textContent: null }).textContent;
  out.defaultNames = names(page);
  out.defaultShowing = showing(page);
  out.defaultReads = reads();
  // A browser inserts a null argument of replaceChildren/append as the text "null" (the shim does the same).
  const nullText = async (opts) => { const { page: p } = await open(opts); return p.all((e) => e._childNodes.some((c) => !(c.tagName) && c.data === 'null')).length; };
  out.nullTexts = [await nullText(), await nullText({ query: 'project=alpha&notin=1' }), await nullText({ su: true, query: 'project=alpha' })];
  out.routeName = (routes.matchRoute('/agents') || {}).name;
  // Online's edge: inside and just outside ONLINE_MINUTES, never seen, and an unreadable stamp.
  out.onlineEdges = [ago(14), ago(16), null, 'not a time'].map((t) => view.isOnline({ last_seen_at: t }, NOW));
  out.onlineMinutes = view.ONLINE_MINUTES;
});

// -- R2: each filter narrows, is written to the query, and is read back from it ---------------------------------
await section('s2', async () => {
  const each = {};
  for (const [key, value] of [['project', 'beta'], ['online', 'online'], ['online', 'quiet']]) {
    const { page, writes } = await open();
    await choose(page, key, value);
    const written = writes.slice(-1)[0] || null;
    const again = await open({ query: written ? new URLSearchParams(written.params).toString() : '' });
    each[key + '=' + value] = { names: names(page), written, token: written && written.token, reloadNames: names(again.page),
      reloadControl: (control(again.page, key) || {}).value || null, readsAfter: reads() };
  }
  // Role here needs a project.
  {
    const { page, writes } = await open({ query: 'project=alpha' });
    out.roleShownWithProject = Boolean(control(page, 'role'));
    await choose(page, 'role', 'coordinator');
    each['role=coordinator'] = { names: names(page), written: writes.slice(-1)[0] || null };
    await choose(page, 'role', 'member');
    each['role=member'] = { names: names(page), written: writes.slice(-1)[0] || null };
    const none = await open();
    out.roleShownWithoutProject = Boolean(control(none.page, 'role'));
  }
  out.filters = each;
  // The in-project line on each card.
  {
    const { page } = await open({ query: 'project=alpha' });
    out.inLines = [];
    await eachPanel(page, (panel) => { out.inLines.push(...panel.all((e) => e.attributes['data-in-project'] !== undefined).map((e) => e.textContent)); });
  }
  // The remembered project is the default, when the viewer holds it; an explicit all overrides it.
  {
    const held = await open({ remembered: 'beta' });
    out.rememberedNames = names(held.page);
    out.rememberedShowing = showing(held.page);
    const over = await open({ remembered: 'beta', query: 'project=all' });
    out.rememberedOverriddenNames = names(over.page);
    const notHeld = await open({ remembered: 'zeta' });
    out.rememberedNotHeldNames = names(notHeld.page);
  }
  // A project switch carries none of these keys.
  out.switchQuery = routes.switchQuery('project=beta&owner=all&role=coordinator&online=online&notin=1');
  out.switchFromAgents = routes.switchTarget('/agents?project=beta&online=online', 'alpha', ['people', 'agents', 'settings']).path;
  out.filterKeys = view.AGENT_FILTER_KEYS;
  out.switchKeys = routes.SWITCH_FILTER_KEYS;
});

// -- R3: the Showing line ----------------------------------------------------------------------------------------
await section('s3', async () => {
  const { page, writes } = await open();
  out.showingBefore = showing(page);
  await choose(page, 'online', 'online');
  out.showingAfterOnline = showing(page);
  await choose(page, 'project', 'beta');
  out.showingAfterTwo = showing(page);
  out.changeLinks = byAction(page, 'change-filters').length;
  const before = writes.length;
  await byAction(page, 'show-all')[0].dispatch('click');
  await settle();
  out.showAllWrites = writes.length - before;
  out.showAllWritten = writes.slice(-1)[0];
  out.showingAfterShowAll = showing(page);
  out.namesAfterShowAll = names(page);
});

// -- R4 and condition 2: an owner's rows of other people's agents; nothing else adds a read -----------------------
await section('s4', async () => {
  const { page } = await open();
  await choose(page, 'project', 'alpha');
  await settle();
  const panel = page.all((e) => e.attributes['data-panel'] === 'agents-in-project')[0] || null;
  out.ownerPanelRows = panel ? panel.all((e) => e.attributes['data-project-agent'] !== undefined).map((e) => e.attributes['data-project-agent']) : null;
  out.ownerPanelButtons = panel ? panel.all((e) => e.tagName === 'BUTTON').length : null;
  out.ownerPanelText = panel ? panel.textContent : null;
  out.ownerReads = reads();
  // Every other filter, the toggle and show all: no further read.
  const n = calls.length;
  for (const [k, v] of [['online', 'online'], ['online', 'all'], ['role', 'coordinator'], ['role', 'all'], ['notin', true], ['notin', false], ['project', 'beta'], ['project', 'alpha']]) await choose(page, k, v);
  await byAction(page, 'show-all')[0].dispatch('click');
  await settle();
  out.filterRequests = calls.slice(n).map(([m, p]) => m + ' ' + p);
  // Role here narrows the owner rows too.
  await choose(page, 'project', 'alpha');
  await choose(page, 'role', 'member');
  const p2 = page.all((e) => e.attributes['data-panel'] === 'agents-in-project')[0] || null;
  out.ownerRowsMember = p2 ? p2.all((e) => e.attributes['data-project-agent'] !== undefined).map((e) => e.attributes['data-project-agent']) : [];
});
await section('s5', async () => {
  // A project the viewer does not own: no read of its agents.
  const { page } = await open();
  await choose(page, 'project', 'beta');
  await settle();
  out.nonOwnerReads = reads();
  out.nonOwnerPanel = page.all((e) => e.attributes['data-panel'] === 'agents-in-project').length;
});
await section('s6', async () => {
  // A superuser who is not a member: the server's role word is `superuser`, which the route admits.
  const { page } = await open({ su: true });
  await choose(page, 'project', 'alpha');
  await settle();
  out.superuserReads = reads();
});

// -- R5: include my agents not in <project> ------------------------------------------------------------------------
await section('s7', async () => {
  const { page } = await open({ query: 'project=alpha' });
  out.toggleShown = Boolean(control(page, 'notin'));
  await choose(page, 'notin', true);
  const panel = page.all((e) => e.attributes['data-panel'] === 'agents-not-in-project')[0] || null;
  out.notInRows = panel ? panel.all((e) => e.attributes['data-not-in'] !== undefined).map((e) => e.attributes['data-not-in']) : null;
  out.notInButtons = panel ? panel.all((e) => e.tagName === 'BUTTON').map((b) => b.textContent) : null;
  const n = calls.length;
  const add = panel.all((e) => e.attributes['data-not-in'] === 'agt_egret')[0].all((e) => e.tagName === 'BUTTON')[0];
  await add.dispatch('click');
  await settle();
  out.addRequests = calls.slice(n).filter(([m]) => m !== 'GET');
  const archived = await open({ query: 'project=iota' });
  out.toggleOnArchived = Boolean(control(archived.page, 'notin'));
});
await section('s8', async () => {
  const { page } = await open({ su: true, query: 'project=alpha&owner=all&notin=1' });
  const panel = page.all((e) => e.attributes['data-panel'] === 'agents-not-in-project')[0] || null;
  out.suNotInRows = panel ? panel.all((e) => e.attributes['data-not-in'] !== undefined).map((e) => e.attributes['data-not-in']) : null;
  out.suAsk = panel ? panel.all((e) => e.attributes['data-ask'] !== undefined).map((e) => [e.attributes['data-ask'], e.textContent, e.all((x) => x.tagName === 'BUTTON').length]) : null;
});

// -- R6: one route to add an agent to a project --------------------------------------------------------------------
await section('s9', async () => {
  const { page } = await open();
  const n = calls.length;
  const block = (await openPanel(page, 'agt_lark')).all((e) => e.tagName === 'DIV' && e.attributes['data-agent'] === 'agt_lark')[0];
  const form = block.all((e) => e.tagName === 'FORM' && e.all((x) => x.tagName === 'INPUT' && x.attributes.name === 'project').length)[0];
  const box = form.all((e) => e.tagName === 'INPUT' && e.value === 'alpha')[0];
  box.checked = true;
  await form.dispatch('submit');
  await settle();
  out.projectsFormRequests = calls.slice(n).filter(([m]) => m !== 'GET');
});

// -- R7: one condition for the claiming Save and the Settings lede -------------------------------------------------
await section('s10', async () => {
  const ledes = {};
  const saves = {};
  for (const pid of ['iota', 'gamma', 'delta']) {
    const p = PROJECTS.find((x) => x.id === pid);
    ledes[pid] = project.settingsLede(p, false);
    const panel = project.claimingPanel({ api: createApi(transport), href: (x) => '#' + x }, p);
    await settle();
    saves[pid] = panel.all((e) => e.tagName === 'BUTTON' && e.textContent === 'Save').length;
  }
  out.ledes = ledes;
  out.claimingSaves = saves;
});

// -- R1 through the app: the rail and the page ----------------------------------------------------------------------
await section('s11', async () => {
  class Storage { constructor() { this.map = new Map(); } getItem(k) { return this.map.has(k) ? this.map.get(k) : null; } setItem(k, v) { this.map.set(k, String(v)); } removeItem(k) { this.map.delete(k); } }
  const app = await import(appUrl);
  superuser = false;
  const root = document.createElement('div');
  document.body.appendChild(root);
  location.hash = '#/agents';
  await app.start(root, { transport, storage: new Storage() });
  await settle(); await settle();
  out.rail = root.all((e) => e.tagName === 'A' && String(e.className || '').split(/\s+/).includes('nav-link')).map((a) => [a.attributes.href, a.textContent.trim()]).filter(([href]) => href === '#/agents');
  out.appTitle = title(root.querySelector('#main'));
  // The app's own setQuery writes the filter into the hash without a new history entry.
  const select = root.all((e) => e.attributes['data-agent-filter'] === 'online')[0];
  if (select) { select.value = 'online'; await select.dispatch('change'); await settle(); }
  out.appHash = location.hash;
});

console.log(JSON.stringify(out));
