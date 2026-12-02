// kittrial-5bb.636: the Agents page hides no agent by default. Runs web/js/views/agents.js under Node with
// tests/web_dom_shim.mjs against a stubbed GET /v1/agents that pages by `limit` and `cursor` the way the route does
// (MAX_PAGE 100) and records every request.
//
// argv: shim URL, app.js URL, agents.js URL. Prints one JSON object of observations; tests/test_agents_636.py
// asserts on it.
const [shimUrl, appUrl, agentsUrl] = process.argv.slice(2);
await import(shimUrl);
globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
globalThis.window = { isSecureContext: false, addEventListener() {}, scrollTo() {} };
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settle = () => pause(30);

const MAX_PAGE = 100;
const agent = (n, owner, ownerName) => ({ id: 'agt_' + String(n).padStart(4, '0'), name: 'Agent ' + n, display_name: 'Agent ' + n,
  owner, owner_display_name: ownerName, enabled: true, projects: [], coordinates: [], credentials: [], scopes: ['tasks'],
  scopes_source: 'set', attention: { state: 'idle', counts: { claimable: 0 } } });
// The 11-30 roster: 12 agents of the superuser and 2 of another owner.
const FOURTEEN = Array.from({ length: 12 }, (_, i) => agent(i + 1, 'usr_admin', 'Admin'))
  .concat([agent(13, 'usr_cora', 'Cora Lee'), agent(14, 'usr_cora', 'Cora Lee')]);
const HUNDRED_TWENTY = Array.from({ length: 120 }, (_, i) => agent(i + 1, i % 3 ? 'usr_admin' : 'usr_cora', i % 3 ? 'Admin' : 'Cora Lee'));
const ALEX = [agent(1, 'usr_alex', 'Alex'), agent(2, 'usr_alex', 'Alex'), agent(3, 'usr_alex', 'Alex')];

let calls = [];
let roster = FOURTEEN;
let superuser = true;
function transport(method, path) {
  const [p, q] = path.split('?');
  const query = new URLSearchParams(q || '');
  calls.push([method, p, Object.fromEntries(query)]);
  let data = { items: [] };
  if (p === '/v1/sessions/current') data = { user: { id: superuser ? 'usr_admin' : 'usr_alex', superuser }, csrf_token: 'tok' };
  else if (p === '/v1/projects') data = { items: [] };
  else if (p === '/v1/agents' && method === 'GET') {
    // The route: limit defaults to 50 and is refused above MAX_PAGE; the cursor is where the last page ended.
    const limit = query.has('limit') ? Number(query.get('limit')) : 50;
    if (limit > MAX_PAGE) return Promise.resolve({ status: 422, data: { error: { code: 'invalid', message: 'limit' } } });
    const start = Number(query.get('cursor') || 0);
    const items = roster.slice(start, start + limit);
    const owners = new Set(roster.map((a) => a.owner));
    data = { items, total: roster.length, next_cursor: start + limit < roster.length ? String(start + limit) : null,
      multiple_owners: owners.size > 1 };
  }
  return Promise.resolve({ status: 200, data });
}

const { createApi } = await import(new URL('./api.js', appUrl).href);
const view = await import(agentsUrl);
const out = { errors: {} };
async function section(name, fn) { try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 400); } }

// kittrial-5bb.630: the agents are table rows now (`TR[data-agent]` in table.agent-table), not cards.
const cards = (page) => page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined).map((d) => d.attributes['data-agent']);
const pagers = (page) => page.all((e) => e.attributes['data-agent-pages'] !== undefined);
const pagerText = (el) => el.all((e) => e.tagName === 'SPAN')[0].textContent;
const pagerButtons = (el) => el.all((e) => e.tagName === 'BUTTON').map((b) => b.textContent);
const choice = (page, label) => page.all((e) => e.attributes['data-mine-choice'] === label)[0] || null;
const showing = (page) => { const p = page.all((e) => e.attributes['data-showing'] !== undefined)[0]; return p ? p.textContent : null; };
const agentReads = () => calls.filter(([m, p]) => m === 'GET' && p === '/v1/agents').map(([, , q]) => q);
// Where each pager sits: before the first card, or after the last one, in document order.
function placement(page) {
  const order = page.all((e) => e.attributes['data-agent-pages'] !== undefined || (e.tagName === 'TR' && e.attributes['data-agent'] !== undefined)); // kittrial-5bb.630: rows, not cards
  const firstCard = order.findIndex((e) => e.attributes['data-agent'] !== undefined);
  const lastCard = order.length - 1 - [...order].reverse().findIndex((e) => e.attributes['data-agent'] !== undefined);
  return order.map((e, i) => (e.attributes['data-agent-pages'] === undefined ? null : i < firstCard ? 'top' : i > lastCard ? 'bottom' : 'middle')).filter(Boolean);
}
const nullTexts = (page) => page.all((e) => e._childNodes.some((c) => !(c.tagName) && c.data === 'null')).length;

async function open({ su = true, list = FOURTEEN, query = '' } = {}) {
  superuser = su; roster = list; calls = [];
  const writes = [];
  const ctx = { api: createApi(transport), href: (path) => '#' + path, go() {}, render() {}, refreshProjects: async () => {},
    me: su ? { id: 'usr_admin', superuser: true } : { id: 'usr_alex', superuser: false }, projects: [],
    query: new URLSearchParams(query), currentView: () => 'view-1', rememberedProject: () => null,
    setQuery(params, token) { writes.push({ params: { ...params }, token }); ctx.query = new URLSearchParams(params); } };
  const page = await view.list(ctx);
  await settle(); await settle();
  return { page, ctx, writes };
}

// -- 14 agents, a superuser, two owners: every agent on the first page, by default -------------------------------
await section('fourteen', async () => {
  const { page, writes } = await open();
  out.fourteen = { cards: cards(page).length, owners: [...new Set(FOURTEEN.filter((a) => cards(page).includes(a.id)).map((a) => a.owner))].sort(),
    pagers: pagers(page).map(pagerText), buttons: pagers(page).map(pagerButtons), placement: placement(page),
    reads: agentReads(), allPressed: (choice(page, 'All') || { attributes: {} }).attributes['aria-pressed'] || null,
    minePressed: (choice(page, 'Mine') || { attributes: {} }).attributes['aria-pressed'] || null, showing: showing(page), writes: [...writes],
    // The Owner select (.522 s3) names every other owner of the pages read; on .596 r2 it needs loaded.owners.
    ownerOptions: (page.all((e) => e.attributes['data-agent-filter'] === 'owner')[0] || { all: () => [] })
      .all((e) => e.tagName === 'OPTION').map((o) => o.textContent) };
  // Mine is one click away, and the Showing line names the narrowing.
  const mine = choice(page, 'Mine');
  if (mine) { await mine.dispatch('click'); await settle(); await settle(); }
  out.fourteenMine = { cards: cards(page).length, showing: showing(page), written: writes.slice(-1)[0] || null, pagers: pagers(page).map(pagerText) };
  // Read back from the query Mine wrote: a reload keeps Mine; an empty query is All again.
  const again = await open({ query: writes.length ? new URLSearchParams(writes.slice(-1)[0].params).toString() : '' });
  out.fourteenMineReload = cards(again.page).length;
});

// -- 120 agents: kittrial-5bb.630 the page reads both server pages (no Next/Previous); count at the top and the bottom --
await section('hundredTwenty', async () => {
  const { page } = await open({ list: HUNDRED_TWENTY });
  out.hundredTwenty = { cards: cards(page).length, pagers: pagers(page).map(pagerText), buttons: pagers(page).map(pagerButtons),
    placement: placement(page), reads: agentReads(), nulls: nullTexts(page) };
  // kittrial-5bb.630: there is no Next button to press; hundredTwentyNext keeps the (unchanged) observation of any Next/Previous control.
  out.hundredTwentyNext = { nextButtons: page.all((e) => e.tagName === 'BUTTON' && /^(Next|Previous) agents$/.test(e.textContent)).length };
});

// -- a non-superuser: the default is All, which shows exactly what the server returned --------------------------
await section('member', async () => {
  const { page, writes } = await open({ su: false, list: ALEX });
  out.member = { cards: cards(page), reads: agentReads(), writes: [...writes], showing: showing(page), pagers: pagers(page).map(pagerText),
    nulls: nullTexts(page) };
  out.member.returned = ALEX.map((a) => a.id);
});

// -- r2 (codexrev M4): a member's default stays All after a filter change; Online alone is written ------------------
await section('memberOnline', async () => {
  const { page, writes } = await open({ su: false, list: ALEX });
  const select = page.all((e) => e.tagName === 'SELECT' && e.attributes['data-agent-filter'] === 'online')[0];
  select.value = 'online';
  await select.dispatch('change'); await settle(); await settle();
  out.memberOnline = { written: writes.slice(-1)[0] ? writes.slice(-1)[0].params : null, reads: agentReads() };
});

// -- r2 (codexrev SHOULD): an owner seen on page one keeps its name in the Owner select after Next -----------------
await section('ownerAcrossPages', async () => {
  const roster = [agent(1, 'usr_first', 'First Page Owner')]
    .concat(Array.from({ length: 120 }, (_, i) => agent(i + 2, i % 2 ? 'usr_admin' : 'usr_cora', i % 2 ? 'Admin' : 'Cora Lee')));
  const { page } = await open({ list: roster });
  const options = () => (page.all((e) => e.attributes['data-agent-filter'] === 'owner')[0] || { all: () => [] })
    .all((e) => e.tagName === 'OPTION').map((o) => o.textContent);
  out.ownerAcrossPages = { first: options() };
  const next = pagers(page)[0].all((e) => e.tagName === 'BUTTON' && e.textContent === 'Next agents')[0];
  await next.dispatch('click'); await settle(); await settle();
  out.ownerAcrossPages.next = options();
  out.ownerAcrossPages.cards = cards(page).length;
  out.ownerAcrossPages.reads = agentReads().length;
});

// -- the filters, as functions: All is the default and the bare query; Mine is written --------------------------
await section('filters', async () => {
  out.defaultOwner = view.readAgentFilters(new URLSearchParams('')).owner;
  out.mineOwner = view.readAgentFilters(new URLSearchParams('owner=mine')).owner;
  const base = view.readAgentFilters(new URLSearchParams(''));
  out.allQuery = view.agentFilterQuery(base);
  out.mineQuery = view.agentFilterQuery({ ...base, owner: 'mine' });
});

// -- no "null" text: a superuser, a member, the audit box, a clipped page ----------------------------------------
await section('nulls', async () => {
  const su = await open();
  const member = await open({ su: false, list: ALEX });
  const audit = await open();
  const box = audit.page.all((e) => e.attributes['data-filter'] === 'unconfirmed-scopes')[0];
  if (box) { box.checked = true; await box.dispatch('change'); await settle(); await settle(); }
  const clipped = await open({ list: HUNDRED_TWENTY });
  out.nullTexts = [nullTexts(su.page), nullTexts(member.page), box ? nullTexts(audit.page) : -1, nullTexts(clipped.page)];
  out.auditNote = Boolean(audit.page.all((e) => e.attributes['data-audit-note'] !== undefined).length);
});

console.log(JSON.stringify(out));
