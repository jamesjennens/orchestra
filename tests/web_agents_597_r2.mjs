// kittrial-5bb.597 slice 1, round 2 (RULING-k597s1-r2.md): the reviewer's findings F1 to F6 under Node
// (tests/web_dom_shim.mjs), against a stubbed transport with a delay per request, so two actions can overlap.
// argv: shim URL, app.js URL, agents.js URL. Prints one JSON object; tests/test_agents_597_r2.py asserts on it.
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


// server.delay(method, path) is how many ms the answer takes; server.refuseList and server.refuseKeys refuse.
let server = {};
let calls = [];
const secretOf = (id) => 'not-a-real-secret-of-' + id;
function transport(method, path, headers, body) {
  const [p, query] = path.split('?');
  calls.push({ method, path: p, query: query || '', body });
  const id = p.split('/')[3];
  let status = 200;
  let data = { items: [] };
  if (method === 'POST' && /\/credentials$/.test(p)) { status = 201; data = { agent: id, credential: { id: id + '-new', secret: secretOf(id), scopes: ['read'] } }; }
  else if (method === 'POST' && /\/extend$/.test(p)) {
    if ((server.refuseKeys || []).includes(p.split('/')[5])) { status = 409; data = { error: { code: 'conflict', message: 'Not this one.' } }; }
    else data = { credential: { id: p.split('/')[5], expires_at: ahead(24 * 60) } };
  } else if (p === '/v1/agents' && method === 'GET') {
    if (server.refuseList) { status = 422; data = { error: { code: 'refused', message: 'Not now.' } }; }
    else data = { items: server.items, total: server.items.length, next_cursor: null, extend_all_expiring: true, multiple_owners: false };
  } else if (/^\/v1\/agents\/[a-z0-9_]+$/.test(p) && method === 'GET') data = server.items.find((a) => a.id === id) || null;
  else if (p === '/v1/scores') data = { by_lane: [] };
  const answer = { status, data: JSON.parse(JSON.stringify(data)) };
  return new Promise((resolve) => setTimeout(() => resolve(answer), server.delay ? server.delay(method, p) || 0 : 0));
}

const { createApi } = await import(new URL('./api.js', appUrl).href);
const view = await import(agentsUrl);
const out = { errors: {} };
async function section(name, fn) { try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 700); } }
const by = (root, attr, value) => (root ? root.all((e) => e.attributes[attr] !== undefined && (value === undefined || e.attributes[attr] === value)) : []);
const one = (root, attr, value) => by(root, attr, value)[0] || null;
const text = (e) => (e ? e.textContent.trim() : null);
const classes = (e) => (e ? String(e.className || e.attributes.class || '').split(/\s+/).filter(Boolean) : []);
const button = (root, label) => (root ? root.all((e) => e.tagName === 'BUTTON' && e.textContent.trim() === label)[0] || null : null);
const rowsOf = (page) => page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined);
const ids = (page) => rowsOf(page).map((r) => r.attributes['data-agent']);
const row = (page, id) => rowsOf(page).find((r) => r.attributes['data-agent'] === id) || null;
const cell = (page, id, col) => { const r = row(page, id); return r ? r.all((e) => e.tagName === 'TD' && classes(e).includes(col))[0] || null : null; };
const panels = (page) => by(page, 'data-agent-panel').map((e) => e.attributes['data-agent-panel']);
const panelOf = (page, id) => one(page, 'data-agent-panel', id);
const opener = (page, id) => one(page, 'data-open-row', id);
const body = () => document.body.textContent;
const count = (root, attr) => by(root, attr).filter((e) => !e.hidden).length;
const critToasts = () => document.body.all((e) => classes(e).includes('toast') && classes(e).includes('crit')).map(text);
const wizards = () => by(document.body, 'data-setup-wizard').length;
async function until(what, done) {
  for (let i = 0; i < 400; i += 1) { if (done()) return; await pause(5); }
  throw new Error('waited in vain for ' + what);
}

const ADMIN = { id: 'usr_admin', superuser: true, display_name: 'Admin' };
const PROJECTS = [{ id: 'alpha', name: 'Alpha', role: 'contributor' }, { id: 'beta', name: 'Beta', role: 'contributor' }];
const pair = () => [mine('agt_one', 'One', { projects: ['alpha'] }), mine('agt_two', 'Two', { projects: ['beta'] })];
let renders = 0;
async function open(items, { query = '', ...rest } = {}) {
  view.closeSetupWizard();
  server = { items, ...rest };
  calls = []; selection = ''; window.scrollY = 0;
  // One by one: the shim's replaceChildren leaves parentNode set, and toast() would write into a holder that is gone.
  for (const child of [...document.body.childNodes]) child.remove();
  document.activeElement = document.body;
  const token = 'view-' + (renders += 1);
  const ctx = { api: createApi(transport), href: (p) => '#' + p, go() {}, render() {}, refreshProjects: async () => {}, me: ADMIN, projects: PROJECTS, projectsRead: true,
    query: new URLSearchParams(query), token, currentView: () => ctx.token, rememberedProject: () => null, onLeave: () => () => {}, writes: [],
    setQuery(params, from) { if (from !== ctx.token) return; ctx.writes.push({ ...params }); ctx.query = new URLSearchParams(params); } };
  location.hash = '#/agents';
  const page = await view.list(ctx);
  document.body.appendChild(page);
  return { page, ctx, last: () => ctx.writes[ctx.writes.length - 1] || null };
}
const listed = (page) => until('the rows', () => ids(page).length > 0);
const openRow = async (page, id) => { if (!panels(page).includes(id)) await click(opener(page, id)); };
const type = (page, value) => { const input = one(page, 'data-filter', 'agents'); input.value = value; fire(input, 'input'); };
const choose = async (page, name, value) => { const c = one(page, 'data-agent-filter', name); c.value = value; await fire(c, 'change').done; await settle(); };
const confirmNow = async (label) => { const d = dialogs().filter(isOpen).pop(); const b = button(d, label); if (!b) return false; fire(b, 'click'); await settle(); return true; };

// Presses "Save and issue a new secret" for one agent and confirms it; the POST is then on its way.
async function issue(page, id) {
  await openRow(page, id);
  const form = button(panelOf(page, id), 'Save and issue a new secret').parentNode.parentNode;
  fire(form, 'submit');
  await settle();
  if (!await confirmNow('Issue new secret')) throw new Error('no confirmation for ' + id);
}
const posted = (id) => calls.filter((c) => c.method === 'POST' && c.path === `/v1/agents/${id}/credentials`).length;
const secretShown = (id) => body().includes(secretOf(id));
const dismiss = async () => click(one(document.body, 'data-action', 'wizard-done'));

// -- F1: a one-time secret on screen is never removed by another action ------------------------------------------------
await section('reopen', async () => {
  // The reviewer's repro: One's secret is on its way, "Set up folder" is pressed for Two, and Two's read ends last.
  const { page } = await open(pair(), { delay: (method, p) => (method === 'POST' ? 120 : p === '/v1/agents/agt_two' ? 260 : 0) });
  await listed(page);
  await issue(page, 'agt_one');
  await openRow(page, 'agt_two');
  const setUp = page.all((e) => e.tagName === 'BUTTON' && e.attributes['aria-label'] === 'Set up the folder for Two')[0];
  const asked = fire(setUp, 'click');
  await until('the first secret', () => secretShown('agt_one'));
  const before = { first: secretShown('agt_one'), wizards: wizards() };
  await asked.done; await settle();
  const o = out.reopen = { posted: posted('agt_one'), before, after: { first: secretShown('agt_one'), wizards: wizards() },
    refused: critToasts() };
  await dismiss();
  o.dismissed = { first: secretShown('agt_one'), wizards: wizards() };
  await fire(setUp, 'click').done; await settle();
  o.askedAgain = { wizards: wizards(), forTwo: wizards() ? by(document.body, 'data-setup-wizard')[0].textContent.includes('agt_two') : false };
});

await section('two', async () => {
  // Two secrets are issued at once: the second waits until the person has dismissed the first; neither is lost.
  const { page } = await open(pair(), { delay: (method, p) => (method !== 'POST' ? 0 : p.includes('agt_one') ? 500 : 700) });
  await listed(page);
  await issue(page, 'agt_one');
  await issue(page, 'agt_two');
  await until('the first secret', () => secretShown('agt_one'));
  await pause(600);
  const shown = () => ({ first: secretShown('agt_one'), second: secretShown('agt_two'), wizards: wizards() });
  out.two = { posted: [posted('agt_one'), posted('agt_two')], both: shown(), said: /secret for Two/.test(body()) };
  await dismiss(); await settle();
  out.two.next = shown();
  await dismiss(); await settle();
  out.two.end = shown();
});

await section('waitingLeft', async () => {
  // The page is left while the second secret waits: it is never mounted over another page, and never dropped in silence.
  const { page, ctx } = await open(pair(), { delay: (method, p) => (method !== 'POST' ? 0 : p.includes('agt_one') ? 500 : 700) });
  await listed(page);
  await issue(page, 'agt_one');
  await issue(page, 'agt_two');
  await until('the first secret', () => secretShown('agt_one'));
  await pause(600);
  ctx.token = 'elsewhere';
  location.hash = '#/inbox';
  view.closeSetupWizard();
  await settle();
  out.waitingLeft = { first: secretShown('agt_one'), second: secretShown('agt_two'), wizards: wizards(),
    told: critToasts().filter((t) => /New secret issued for Two, but you left/.test(t)).length };
});

await section('kept', async () => {
  // With a secret on screen: a redraw, a filter, a panel switch and a search leave it there.
  const { page } = await open(pair());
  await listed(page);
  await issue(page, 'agt_one');
  await until('the secret', () => secretShown('agt_one'));
  const k = out.kept = {};
  await click(one(page, 'data-sort', 'name')); k.sort = secretShown('agt_one');
  await openRow(page, 'agt_two'); k.panel = secretShown('agt_one');
  await choose(page, 'project', 'beta'); k.filter = secretShown('agt_one');
  type(page, 'two'); await pause(320); k.search = secretShown('agt_one');
});

// -- F2 and F5: after a failed read ------------------------------------------------------------------------------------
await section('failed', async () => {
  const { page, last } = await open(pair());
  await listed(page);
  await openRow(page, 'agt_two');
  server.refuseList = true;
  const audit = one(page, 'data-filter', 'unconfirmed-scopes');
  audit.checked = true; await fire(audit, 'change').done; await settle();
  const state = () => ({ error: Boolean(button(page, 'Try again')), rows: ids(page).length, audit: count(page, 'data-audit-note'), panels: panels(page).length });
  const f = out.failed = { atOnce: state() };
  type(page, 'Two'); await pause(320);
  f.searched = state(); f.query = last();
  server.refuseList = false;
  await click(button(page, 'Try again')); await settle();
  f.again = { ...state(), panels: panels(page), names: ids(page), query: last() };
});

await section('firstRead', async () => {
  // F5: the URL names an agent and the first read is still out: a search written meanwhile keeps the agent in the URL.
  const { page, last } = await open(pair(), { query: 'agent=agt_two', delay: (method, p) => (p === '/v1/agents' ? 500 : 0) });
  type(page, 'Two'); await pause(320);
  const f = out.firstRead = { rows: ids(page).length, query: last() };
  await listed(page); await settle();
  f.panels = panels(page);
});

// -- F3: a redraw while "Extend selected" runs -------------------------------------------------------------------------
const expiring = (id, name, project) => mine(id, name, { projects: [project] }, [key(id + '-k', { expires_soon: true, expiry_warning: 'warning', expires_at: ahead(48) })]);
const trio = () => [expiring('agt_a', 'Ash', 'alpha'), expiring('agt_b', 'Birch', 'alpha'), expiring('agt_c', 'Cedar', 'beta')];
const extendsOf = () => { const n = {}; for (const c of calls) if (c.method === 'POST' && /\/extend$/.test(c.path)) { const k = c.path.split('/')[5]; n[k] = (n[k] || 0) + 1; } return n; };
const tick = async (page, id) => { const box = one(page, 'data-select', id); box.checked = true; await fire(box, 'change').done; await settle(); };
const bar = (page) => ({ progress: by(page, 'data-bulk-progress').map(text), selected: (one(page, 'data-action', 'extend-selected') || {}).disabled,
  expiring: (one(page, 'data-action', 'extend-all-expiring') || {}).disabled });
const pressAll = async (page) => { for (const name of ['extend-selected', 'extend-all-expiring']) { const b = one(page, 'data-action', name); if (b) { fire(b, 'click'); await settle(); await confirmNow('Extend'); } } };
await section('batch', async () => {
  const { page } = await open(trio(), { delay: (method, p) => (/\/extend$/.test(p) ? 250 : p === '/v1/agents' && extendsOf()['agt_c-k'] ? 400 : 0) });
  await listed(page);
  for (const id of ['agt_a', 'agt_b', 'agt_c']) await tick(page, id);
  fire(one(page, 'data-action', 'extend-selected'), 'click'); await settle();
  await confirmNow('Extend');
  const b = out.batch = { started: bar(page) };
  await click(one(page, 'data-sort', 'name')); b.sorted = bar(page);
  await pressAll(page);
  await choose(page, 'project', 'beta'); b.filtered = bar(page);
  type(page, 'nobody'); await settle(); b.noRows = by(page, 'data-bulk-progress').length;
  type(page, ''); await choose(page, 'project', 'all');
  await until('the third key', () => extendsOf()['agt_c-k']);
  // The last request has ended and the list is being read again: the old rows still say "expires soon".
  await until('the list read', () => calls.filter((c) => c.path === '/v1/agents').length === 2);
  await click(one(page, 'data-sort', 'name'));
  await pressAll(page);
  await until('the report', () => by(page, 'data-bulk-result').length && !by(page, 'data-bulk-progress').length);
  await pause(450);
  b.end = { ...bar(page), extended: by(page, 'data-bulk-state', 'done').length, label: text(one(page, 'data-action', 'extend-selected')) };
  b.posts = extendsOf();
});

await section('refusedKey', async () => {
  // A key the server refused may be tried again: only a key already extended is not sent twice.
  const { page } = await open(trio(), { refuseKeys: ['agt_a-k'] });
  await listed(page);
  await tick(page, 'agt_a');
  for (let i = 0; i < 2; i += 1) { if (i) await tick(page, 'agt_a'); fire(one(page, 'data-action', 'extend-selected'), 'click'); await settle(); await confirmNow('Extend'); await settle(); }
  out.refusedKey = { posts: extendsOf(), expiring: bar(page).expiring };
});

// -- F4: Escape inside the panel ---------------------------------------------------------------------------------------
await section('escape', async () => {
  const { page } = await open(pair());
  await listed(page);
  const e = out.escape = {};
  const tryKey = async (extra) => { await openRow(page, 'agt_one'); await press(panelOf(page, 'agt_one'), 'Escape', extra); return panels(page); };
  e.composing = await tryKey({ isComposing: true });
  e.prevented = await tryKey({ defaultPrevented: true });
  const other = document.createElement('dialog'); other.setAttribute('open', ''); document.body.appendChild(other);
  e.dialog = await tryKey({});
  other.remove();
  e.plain = await tryKey({});
});

// -- F6 (a): the padding round a tick box ------------------------------------------------------------------------------
await section('padding', async () => {
  const { page } = await open(pair());
  await listed(page);
  await click(cell(page, 'agt_one', 'col-select'));
  const padding = panels(page);
  await click(cell(page, 'agt_one', 'col-owner'));
  out.padding = { padding, owner: panels(page) };
});

// -- Round 4 (RULING-k597s1-r4.md), D1: with three or more new secrets, each one is shown in its turn ----------------
// The answer to "issue a new secret" is held until the scenario lets it go, so the order is the same on a slow host.
async function openHeld(items) {
  const opened = await open(items);
  const gates = new Map();
  const gate = (id) => { if (!gates.has(id)) { const g = {}; g.wait = new Promise((resolve) => { g.open = resolve; }); gates.set(id, g); } return gates.get(id); };
  opened.ctx.api = createApi(async (method, path, headers, sent) => {
    const answer = await transport(method, path, headers, sent);
    if (method === 'POST' && /\/credentials$/.test(path)) await gate(path.split('/')[3]).wait;
    return answer;
  });
  await listed(opened.page);
  return { ...opened, release: (id) => gate(id).open() };
}
const TREES = [['agt_ash', 'Ash'], ['agt_birch', 'Birch'], ['agt_cedar', 'Cedar'], ['agt_dogwood', 'Dogwood']];
const trees = (n) => TREES.slice(0, n).map(([id, name]) => mine(id, name, { projects: ['alpha'] }));
const wizardNow = () => by(document.body, 'data-setup-wizard')[0] || null;
// What the person sees: the secrets in the document, and the agents the open wizard names. Its secret screen names an
// agent by id (in its head and in the file name); the made-up secrets hold an id too, so they and the toasts are left out.
const onScreen = () => {
  const wizard = wizardNow();
  const said = wizard ? [...wizard.childNodes].filter((n) => !classes(n).includes('toasts')).map((n) => n.textContent).join(' ').replace(/not-a-real-secret-of-\w+/g, '') : '';
  return { wizards: wizards(), secrets: TREES.filter(([id]) => secretShown(id)).map(([, name]) => name),
    named: TREES.filter(([id]) => said.includes(id)).map(([, name]) => name) };
};
const leftToasts = () => critToasts().filter((t) => /but you left/.test(t));
const waits = (name) => until('the word that ' + name + ' waits', () => body().includes(`The new secret for ${name} is shown when you close this one.`));
// Escape as a browser does it: a cancel event the page may refuse, then the dialog closes.
const escapeWizard = async () => { const d = wizardNow(); if (!d) return; if (!fire(d, 'cancel').defaultPrevented) d.close(); await settle(); };
const closeWizard = async () => { const d = wizardNow(); if (d) d.close(); await settle(); };

for (const [name, close] of [['threeDone', dismiss], ['threeEscape', escapeWizard], ['threeClosed', closeWizard]]) {
  await section(name, async () => {
    const { page, release } = await openHeld(trees(3));
    for (const [id] of TREES.slice(0, 3)) await issue(page, id);
    release('agt_ash'); await until('the first secret', () => secretShown('agt_ash'));
    release('agt_birch'); await waits('Birch');
    release('agt_cedar'); await waits('Cedar');
    const o = out[name] = { posted: TREES.slice(0, 3).map(([id]) => posted(id)), steps: [onScreen()], left: leftToasts() };
    for (let i = 0; i < 3; i += 1) { await close(); o.steps.push(onScreen()); o.left.push(...leftToasts()); }
  });
}

await section('bursts', async () => {
  // Two secrets; the first is dismissed; two more arrive while the second is on screen.
  const { page, release } = await openHeld(trees(4));
  await issue(page, 'agt_ash'); await issue(page, 'agt_birch');
  release('agt_ash'); await until('the first secret', () => secretShown('agt_ash'));
  release('agt_birch'); await waits('Birch');
  const o = out.bursts = { steps: [onScreen()], left: leftToasts() };
  const next = async () => { await dismiss(); o.steps.push(onScreen()); o.left.push(...leftToasts()); };
  await next();
  await issue(page, 'agt_cedar'); await issue(page, 'agt_dogwood');
  release('agt_cedar'); await waits('Cedar');
  release('agt_dogwood'); await waits('Dogwood');
  o.arrived = onScreen();
  await next(); await next(); await next();
  o.posted = TREES.map(([id]) => posted(id));
});

// -- Round 4, D3: one scenario for each mutant that survived the outside review -----------------------------------------
await section('hashLeft', async () => {
  // M1: the page's hash changes and nobody calls closeSetupWizard(): the open wizard hears it by itself.
  const heard = new Set();
  const { addEventListener, removeEventListener } = window;
  window.addEventListener = (kind, fn) => { if (kind === 'hashchange') heard.add(fn); };
  window.removeEventListener = (kind, fn) => { if (kind === 'hashchange') heard.delete(fn); };
  try {
    const { page, release } = await openHeld(trees(2));
    await issue(page, 'agt_ash'); await issue(page, 'agt_birch');
    release('agt_ash'); await until('the first secret', () => secretShown('agt_ash'));
    release('agt_birch'); await waits('Birch');
    const o = out.hashLeft = { before: onScreen(), listening: heard.size };
    location.hash = '#/inbox';
    for (const fn of [...heard]) fn({ type: 'hashchange' });
    await settle();
    Object.assign(o, { after: onScreen(), left: leftToasts() });
  } finally { Object.assign(window, { addEventListener, removeEventListener }); }
});

await section('closedHere', async () => {
  // M2: closeSetupWizard() while the page is still /agents, as when the session ends there.
  const { page, release } = await openHeld(trees(2));
  await issue(page, 'agt_ash'); await issue(page, 'agt_birch');
  release('agt_ash'); await until('the first secret', () => secretShown('agt_ash'));
  release('agt_birch'); await waits('Birch');
  const o = out.closedHere = { before: onScreen() };
  view.closeSetupWizard(); await settle();
  Object.assign(o, { hash: location.hash, after: onScreen() });
});

await section('secretless', async () => {
  // M3: a wizard without a secret gives way, to another set-up and to a new secret.
  const { page, release } = await openHeld(trees(3));
  const setUp = async (name) => { await fire(page.all((e) => e.tagName === 'BUTTON' && e.attributes['aria-label'] === 'Set up the folder for ' + name)[0], 'click').done; await settle(); };
  const holds = () => { const w = wizardNow(); return { wizards: wizards(), agents: w ? TREES.filter(([id]) => w.textContent.includes(id)).map(([, name]) => name) : [] }; };
  await openRow(page, 'agt_ash'); await setUp('Ash');
  const o = out.secretless = { first: holds() };
  await openRow(page, 'agt_birch'); await setUp('Birch');
  o.second = holds();
  await issue(page, 'agt_cedar');
  release('agt_cedar'); await pause(200); await settle();
  Object.assign(o, { secret: onScreen(), refused: critToasts() });
});

// M6: both extend buttons are pressed and both questions stand open; then both are confirmed, in either order.
for (const [name, upper] of [['bothUpperFirst', true], ['bothLowerFirst', false]]) {
  await section(name, async () => {
    const { page } = await open(trio(), { delay: (method, p) => (/\/extend$/.test(p) ? 150 : 0) });
    await listed(page);
    for (const id of ['agt_a', 'agt_b', 'agt_c']) await tick(page, id);
    fire(one(page, 'data-action', 'extend-selected'), 'click'); await settle();
    fire(one(page, 'data-action', 'extend-all-expiring'), 'click'); await settle();
    const asked = dialogs().filter(isOpen);
    const o = out[name] = { asked: asked.length, keys: asked.map((d) => by(d, 'data-confirm-key').length) };
    for (const d of upper ? [...asked].reverse() : asked) fire(button(d, 'Extend'), 'click');
    await until('the report', () => by(page, 'data-bulk-result').length && !by(page, 'data-bulk-progress').length);
    await pause(600);
    Object.assign(o, { open: dialogs().filter(isOpen).length, posts: extendsOf() });
  });
}

view.closeSetupWizard();
console.log(JSON.stringify(out));
process.exit(0);
