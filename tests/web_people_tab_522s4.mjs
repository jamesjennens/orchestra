// kittrial-5bb.522 slice 4: the installation People tab (docs/design/PROJECT_CROSS_SECTION_DESIGN.md §3.1, §6, §7 slice 4, §8 Q2).
// Runs web/js/views/people.js, web/js/views/admin.js, web/js/views/project.js, web/js/app.js and web/js/routes.js
// under Node with tests/web_dom_shim.mjs against a stubbed transport that records every request and tracks concurrency.
//
// argv: [script], shim URL, app.js URL, people.js URL, admin.js URL, project.js URL, routes.js URL.
// Prints one JSON object of observations; tests/test_people_tab_522s4.py asserts on it.
const [shimUrl, appUrl, peopleUrl, adminUrl, projectUrl, routesUrl] = process.argv.slice(2);
await import(shimUrl);

globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
const listeners = {};
globalThis.window = {
  isSecureContext: false,
  addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
  scrollTo() {},
};
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settle = () => pause(30);

class Storage {
  constructor() { this.map = new Map(); }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { this.map.set(k, String(v)); }
  removeItem(k) { this.map.delete(k); }
}

const PROJECTS_2 = [
  { id: 'alpha', name: 'Alpha', role: 'owner', can_coordinate: true, usable: true, archived: false },
  { id: 'beta', name: 'Beta', role: 'contributor', can_coordinate: false, usable: true, archived: false },
];
const PROJECTS_WITH_ARCHIVED = [
  ...PROJECTS_2,
  { id: 'iota', name: 'Iota', role: 'owner', can_coordinate: true, usable: true, archived: true },
];
const PROJECTS_55 = Array.from({ length: 55 }, (_, i) => ({
  id: `p${String(i + 1).padStart(2, '0')}`,
  name: `Project ${String(i + 1).padStart(2, '0')}`,
  role: 'contributor',
  can_coordinate: false,
  usable: true,
  archived: false,
}));

// Accounts for superuser read (GET /v1/accounts).
const ALL_ACCOUNTS = [
  { id: 'usr_admin', username: 'admin', display_name: 'Admin Root', disabled: false, superuser: true, created_at: '2026-10-01T00:00:00Z', project_grant: null, projects_created: 0 },
  { id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', disabled: false, superuser: false, created_at: '2026-10-02T00:00:00Z', project_grant: null, projects_created: 0 },
  { id: 'usr_carl', username: 'carl', display_name: 'Carl Novak', disabled: false, superuser: false, created_at: '2026-10-03T00:00:00Z', project_grant: null, projects_created: 0 },
  { id: 'usr_ben', username: 'ben', display_name: 'Ben Unknown', disabled: false, superuser: false, created_at: '2026-10-04T00:00:00Z', project_grant: null, projects_created: 0 },
  { id: 'usr_dana', username: 'dana', display_name: 'Dana Zero', disabled: false, superuser: false, created_at: '2026-10-05T00:00:00Z', project_grant: null, projects_created: 0 },
  { id: 'usr_ed', username: 'ed', display_name: 'Ed Disabled', disabled: true, superuser: false, created_at: '2026-10-06T00:00:00Z', project_grant: null, projects_created: 0 },
];

// Members per project:
// Alpha: caller is owner -> server sends boolean `disabled` (http_auth.py:4114-4116).
const ALPHA_MEMBERS = [
  { user_id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', role: 'coordinator', disabled: false, superuser: false },
  { user_id: 'usr_carl', username: 'carl', display_name: 'Carl Novak', role: 'contributor', disabled: false, superuser: false },
  { user_id: 'usr_ed', username: 'ed', display_name: 'Ed Disabled', role: 'viewer', disabled: true, superuser: false },
];
// Beta: non-superuser is contributor -> server omits `disabled` (http_auth.py:4104-4116).
// Cora is also in Alpha (so her disabled status IS known from Alpha); Ben is only in Beta (so his status is unknown!).
const BETA_MEMBERS_NON_ADMIN = [
  { user_id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', role: 'owner' },
  { user_id: 'usr_ben', username: 'ben', display_name: 'Ben Unknown', role: 'contributor' },
];
const BETA_MEMBERS_ADMIN = [
  { user_id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', role: 'owner', disabled: false, superuser: false },
  { user_id: 'usr_ben', username: 'ben', display_name: 'Ben Unknown', role: 'contributor', disabled: false, superuser: false },
];

const { createApi } = await import(new URL('./api.js', appUrl).href);
const app = await import(appUrl);
const admin = await import(adminUrl);
const project = await import(projectUrl);
const routes = await import(routesUrl);
let peopleView = null;
try { peopleView = await import(peopleUrl); } catch { peopleView = null; }

const out = { errors: {}, peopleModulePresent: Boolean(peopleView) };
async function section(name, fn) {
  try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 600); }
}

const hasClass = (e, name) => String(e.className || '').split(/\s+/).includes(name);
const titleOf = (root) => (root.all((e) => e.tagName === 'H1')[0] || { textContent: null }).textContent;
const showingOf = (root) => { const p = root.all((e) => e.attributes['data-showing'] !== undefined)[0]; return p ? p.textContent : null; };
const countOf = (root) => { const p = root.all((e) => e.attributes['data-people-count'] !== undefined)[0]; return p ? p.textContent : null; };
const tableRows = (root) => root.all((e) => e.tagName === 'TR' && e.attributes['data-person'] !== undefined);
const personIds = (root) => tableRows(root).map((r) => r.attributes['data-person']);
const personRecords = (root) => tableRows(root).map((r) => {
  const tds = r.all((e) => e.tagName === 'TD');
  const links = r.all((e) => e.tagName === 'A').map((a) => [a.attributes.href, a.textContent.trim()]);
  return {
    id: r.attributes['data-person'],
    activeAttr: r.attributes['data-active'] || null,
    cells: tds.map((td) => td.textContent.trim()),
    links,
    selects: r.all((e) => e.tagName === 'SELECT').length,
    buttons: r.all((e) => e.tagName === 'BUTTON').length,
  };
});
const control = (root, key) => root.all((e) => e.attributes['data-people-filter'] === key)[0] || null;
async function choose(root, key, value) {
  const c = control(root, key);
  if (!c) return false;
  c.value = value;
  await c.dispatch(c.tagName === 'INPUT' ? 'input' : 'change');
  await settle();
  return true;
}
function countNullTextNodes(node) {
  let found = 0;
  for (const child of node.childNodes) {
    if (child.tagName) found += countNullTextNodes(child);
    else if (child.textContent === 'null' || child.textContent === 'undefined') found += 1;
  }
  return found;
}

function makeHarness({ su = false, projects = PROJECTS_2, query = '', remembered = null, delayMs = 0, failPids = [], pagedPids = [], accounts = ALL_ACCOUNTS } = {}) {
  const calls = [];
  let inFlight = 0;
  let maxInFlight = 0;
  const writes = [];
  let nextNewId = 1;
  const createdAccounts = [...accounts];

  async function transport(method, path, _headers, body) {
    const [p, qs] = path.split('?');
    const parsedBody = body ? JSON.parse(body) : null;
    calls.push([method, p, parsedBody, qs || '']);
    const isMembers = /^\/v1\/projects\/([^/]+)\/members$/.exec(p);
    if (isMembers && method === 'GET') {
      inFlight += 1;
      if (inFlight > maxInFlight) maxInFlight = inFlight;
      if (delayMs > 0) await pause(delayMs);
      inFlight -= 1;
      const pid = isMembers[1];
      if (failPids.includes(pid)) return { status: 500, data: { error: 'boom', message: 'Backend failed' } };
      let items;
      if (pid === 'alpha') items = ALPHA_MEMBERS;
      else if (pid === 'beta') items = su ? BETA_MEMBERS_ADMIN : BETA_MEMBERS_NON_ADMIN;
      else items = [{ user_id: `usr_m_${pid}`, username: `u_${pid}`, display_name: `Member ${pid}`, role: 'contributor' }];
      const next_cursor = pagedPids.includes(pid) ? `cur_${pid}` : null;
      return { status: 200, data: { items, total: items.length + (next_cursor ? 10 : 0), next_cursor } };
    }
    if (p === '/v1/sessions/current') {
      return { status: 200, data: { user: su ? { id: 'usr_admin', username: 'admin', display_name: 'Admin Root', superuser: true } : { id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', superuser: false }, csrf_token: 'tok' } };
    }
    if (p === '/v1/projects') return { status: 200, data: { items: projects } };
    if (/^\/v1\/projects\/([^/]+)$/.test(p) && method === 'GET') {
      const pid = p.split('/')[3];
      return { status: 200, data: projects.find((x) => x.id === pid) || { id: pid, name: pid, role: 'owner', archived: false, usable: true } };
    }
    if (p === '/v1/accounts' && method === 'GET') return { status: 200, data: { items: createdAccounts } };
    if (p === '/v1/accounts' && method === 'POST') {
      const created = { id: `usr_new${nextNewId++}`, username: parsedBody.username, display_name: parsedBody.display_name || parsedBody.username, disabled: false, superuser: false, created_at: '2026-12-12T00:00:00Z' };
      createdAccounts.push(created);
      return { status: 201, data: created };
    }
    if (p === '/v1/accounts/lookup' && method === 'GET') {
      return { status: 200, data: { id: 'usr_new2', username: 'nina', display_name: 'Nina New' } };
    }
    if (/^\/v1\/projects\/([^/]+)\/members\/([^/]+)$/.test(p) && method === 'PUT') {
      return { status: 200, data: { ok: true, role: parsedBody.role } };
    }
    if (p === '/v1/admin/agent-credential-policy') {
      return { status: 200, data: { policy: { profile: 'office', source: 'profile', agent_credential_days: 90, agent_credential_warning_days: 14, agent_credential_urgent_days: 3, agent_credential_extend_all: true, revoke_agent_credentials_on_account_change: true } } };
    }
    if (/\/coordination$/.test(p)) return { status: 200, data: { people: [], agents: [], web_rules: [], host_rules: { state: 'unknown', rules: [] } } };
    return { status: 200, data: { items: [] } };
  }

  const ctx = {
    api: createApi(transport),
    href: (path) => '#' + path,
    go() {},
    render() {},
    refreshProjects: async () => {},
    me: su ? { id: 'usr_admin', username: 'admin', display_name: 'Admin Root', superuser: true } : { id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', superuser: false },
    projects,
    projectsRead: true,
    query: new URLSearchParams(query),
    currentView: () => 'view-1',
    rememberedProject: () => remembered,
    setQuery(params, token) { writes.push({ params: { ...params }, token }); ctx.query = new URLSearchParams(params); },
  };
  return { ctx, calls, writes, transport, getMaxInFlight: () => maxInFlight };
}

// -- 1. Routes & app shell rail --------------------------------------------------------------------------------
await section('routesAndApp', async () => {
  out.routePeopleTab = routes.matchRoute('/people');
  out.routeProjectPeople = routes.matchRoute('/p/alpha/people');
  out.routeAdminUsers = routes.matchRoute('/admin/users');

  // Boot app as non-superuser on #/people
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2 });
    const root = document.createElement('div');
    document.body.appendChild(root);
    location.hash = '#/people';
    await app.start(root, { transport: h.transport, storage: new Storage() });
    await settle(); await settle();
    const navLinks = root.all((e) => e.tagName === 'A' && hasClass(e, 'nav-link')).map((a) => [a.attributes.href, a.textContent.trim()]);
    out.nonSuRailTop = navLinks.filter(([href]) => !href.startsWith('#/p/'));
    out.nonSuAppTitle = titleOf(root.querySelector('#main'));
    out.nonSuAppNulls = countNullTextNodes(root.querySelector('#main'));
    out.nonSuAppCalls = h.calls.map(([m, p]) => m + ' ' + p);
  }

  // Boot app as superuser on #/people
  {
    const h = makeHarness({ su: true, projects: PROJECTS_2.map((p) => ({ ...p, role: 'superuser' })) });
    const root = document.createElement('div');
    document.body.appendChild(root);
    location.hash = '#/people';
    await app.start(root, { transport: h.transport, storage: new Storage() });
    await settle(); await settle();
    const navLinks = root.all((e) => e.tagName === 'A' && hasClass(e, 'nav-link')).map((a) => [a.attributes.href, a.textContent.trim()]);
    out.suRailTop = navLinks.filter(([href]) => !href.startsWith('#/p/'));
    out.suAppTitle = titleOf(root.querySelector('#main'));
    out.suAppNulls = countNullTextNodes(root.querySelector('#main'));
  }
});

// -- 2. Non-superuser universe, dedup, unknown active status, filters, Showing line ----------------------------
await section('nonSuperuser', async () => {
  if (!peopleView) throw new Error('people.js not present');
  const h = makeHarness({ su: false, projects: PROJECTS_2 });
  const page = await peopleView.list(h.ctx);
  await settle(); await settle();
  out.nonSuTitle = titleOf(page);
  out.nonSuHeaders = page.all((e) => e.tagName === 'TH').map((th) => th.textContent.trim());
  out.nonSuRows = personRecords(page);
  out.nonSuDefaultShowing = showingOf(page);
  out.nonSuDefaultCount = countOf(page);
  out.nonSuDefaultActiveControl = control(page, 'active') ? control(page, 'active').value : null;
  out.nonSuHasNewPerson = page.all((e) => e.attributes['data-panel'] === 'new-person' || e.attributes['data-action'] === 'new-person').length;
  out.nonSuTruncated = page.all((e) => e.attributes['data-people-truncated'] === 'true').length;
  out.nonSuInitialCalls = h.calls.map(([m, p]) => m + ' ' + p);
  out.nonSuNulls = countNullTextNodes(page);

  // Filter interactions must make ZERO new requests!
  const beforeFilterLen = h.calls.length;

  // Condition 1: Active=yes hides disabled (Ed), keeps active (Cora, Carl), AND MUST NOT hide unknown (Ben)!
  await choose(page, 'active', 'yes');
  out.nonSuActiveYesIds = personIds(page);
  out.nonSuActiveYesCount = countOf(page);
  out.nonSuActiveYesShowing = showingOf(page);

  // Condition 1: Active=no hides active (Cora, Carl), keeps disabled (Ed), AND MUST NOT hide unknown (Ben)!
  await choose(page, 'active', 'no');
  out.nonSuActiveNoIds = personIds(page);
  out.nonSuActiveNoCount = countOf(page);

  // Reset active to any, filter by project=alpha
  await choose(page, 'active', 'any');
  await choose(page, 'project', 'alpha');
  out.nonSuAlphaIds = personIds(page);
  out.nonSuAlphaCount = countOf(page);
  out.nonSuAlphaShowing = showingOf(page);

  // Filter by role=coordinator in Alpha
  await choose(page, 'role', 'coordinator');
  out.nonSuAlphaCoordIds = personIds(page);
  out.nonSuAlphaCoordShowing = showingOf(page);

  // Filter by search q
  await choose(page, 'project', 'all');
  await choose(page, 'role', 'any');
  await choose(page, 'q', 'ben');
  out.nonSuSearchBenIds = personIds(page);
  out.nonSuSearchBenShowing = showingOf(page);
  out.nonSuSearchBenCount = countOf(page);

  // Click show all projects -> 1 write, clears every filter, Showing disappears
  const writesBeforeShowAll = h.writes.length;
  const showAllBtn = page.all((e) => e.attributes['data-action'] === 'show-all')[0];
  await showAllBtn.dispatch('click');
  await settle();
  out.showAllWritesDelta = h.writes.length - writesBeforeShowAll;
  out.showAllLastWrite = h.writes[h.writes.length - 1] || null;
  out.showingAfterShowAll = showingOf(page);
  out.idsAfterShowAll = personIds(page);

  out.nonSuFilterCallsAdded = h.calls.slice(beforeFilterLen).map(([m, p]) => m + ' ' + p);
  out.nonSuAllCalls = h.calls.map(([m, p]) => m + ' ' + p);
});

// -- 3. Reload persistence & remembered project default (GO Condition 2) ---------------------------------------
await section('rememberedAndReload', async () => {
  if (!peopleView) throw new Error('people.js not present');
  // Remembered project Alpha -> Showing line appears on load!
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2, remembered: 'alpha' });
    const page = await peopleView.list(h.ctx);
    await settle(); await settle();
    out.rememberedIds = personIds(page);
    out.rememberedShowing = showingOf(page);
    out.rememberedCount = countOf(page);
    // Click show all projects -> writes project=all so reload stays unfiltered!
    const btn = page.all((e) => e.attributes['data-action'] === 'show-all')[0];
    await btn.dispatch('click');
    await settle();
    out.rememberedShowAllWrite = h.writes[h.writes.length - 1] || null;
    out.rememberedAfterShowAllShowing = showingOf(page);
    out.rememberedAfterShowAllIds = personIds(page);
  }
  // Reload with ?project=all while remembered is still alpha -> stays all, no Showing line!
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2, remembered: 'alpha', query: 'project=all' });
    const page = await peopleView.list(h.ctx);
    await settle(); await settle();
    out.projectAllOverrideIds = personIds(page);
    out.projectAllOverrideShowing = showingOf(page);
  }
  // Reload with ?project=alpha&role=contributor&q=carl -> restores exact filter state and controls!
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2, query: 'project=alpha&role=contributor&q=carl' });
    const page = await peopleView.list(h.ctx);
    await settle(); await settle();
    out.reloadFilteredIds = personIds(page);
    out.reloadControls = {
      project: control(page, 'project')?.value,
      role: control(page, 'role')?.value,
      active: control(page, 'active')?.value,
      q: control(page, 'q')?.value,
    };
    out.reloadShowing = showingOf(page);
  }
  // Filter write carries ctx.currentView() token
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2 });
    const page = await peopleView.list(h.ctx);
    await settle(); await settle();
    await choose(page, 'role', 'owner');
    out.filterWriteToken = (h.writes[h.writes.length - 1] || {}).token || null;
  }
});

// -- 4. Superuser universe + New person + optional add to project + one-route parity ---------------------------
await section('superuserAndNewPerson', async () => {
  if (!peopleView) throw new Error('people.js not present');
  const suProjects = PROJECTS_WITH_ARCHIVED.map((p) => ({ ...p, role: 'superuser' }));
  const h = makeHarness({ su: true, projects: suProjects });
  const page = await peopleView.list(h.ctx);
  await settle(); await settle();
  out.suDefaultActiveControl = control(page, 'active') ? control(page, 'active').value : null;
  out.suDefaultShowing = showingOf(page);
  out.suRows = personRecords(page);
  out.suInitialCalls = h.calls.map(([m, p]) => m + ' ' + p);

  const panel = page.all((e) => e.attributes['data-panel'] === 'new-person')[0];
  out.suHasNewPersonPanel = Boolean(panel);
  const projSelect = panel ? panel.querySelector('#u-project') : null;
  out.suGrantableProjectOptions = projSelect ? projSelect.all((e) => e.tagName === 'OPTION').map((o) => [o.value, o.textContent.trim()]) : [];

  // Create account WITHOUT project -> only POST /v1/accounts, no PUT member
  const callsBefore1 = h.calls.length;
  const form = panel.querySelector('form');
  form.querySelector('#u-username').value = 'olivia';
  form.querySelector('#u-name').value = 'Olivia Only';
  projSelect.value = '';
  await projSelect.dispatch('change');
  await form.dispatch('submit');
  await settle(); await settle();
  out.createAccountOnlyCalls = h.calls.slice(callsBefore1).filter(([m]) => m !== 'GET');

  // Create account WITH project alpha + role coordinator -> POST /v1/accounts then PUT /v1/projects/alpha/members/{uid}
  const callsBefore2 = h.calls.length;
  form.querySelector('#u-username').value = 'nina';
  form.querySelector('#u-name').value = 'Nina New';
  projSelect.value = 'alpha';
  await projSelect.dispatch('change');
  form.querySelector('#u-role').value = 'coordinator';
  await form.dispatch('submit');
  await settle(); await settle();
  out.createWithProjectCalls = h.calls.slice(callsBefore2).filter(([m]) => m !== 'GET');

  // Compare with Project tab's Add member PUT call (one-route rule (a))
  const hp = makeHarness({ su: true, projects: suProjects });
  const projPage = await project.people(hp.ctx, { pid: 'alpha' });
  await settle(); await settle();
  const addForm = projPage.all((e) => e.tagName === 'FORM' && e.querySelector('#m-username'))[0];
  const callsBeforeProj = hp.calls.length;
  addForm.querySelector('#m-username').value = 'nina';
  addForm.querySelector('#m-role').value = 'coordinator';
  await addForm.dispatch('submit');
  await settle(); await settle();
  out.projectTabAddMemberPuts = hp.calls.slice(callsBeforeProj).filter(([m]) => m === 'PUT');

  // Superuser with 0 unarchived projects: create-account still shows, optional add-to-project does NOT
  const hZero = makeHarness({ su: true, projects: [{ id: 'iota', name: 'Iota', role: 'superuser', archived: true, usable: true }] });
  const pageZero = await peopleView.list(hZero.ctx);
  await settle(); await settle();
  const panelZero = pageZero.all((e) => e.attributes['data-panel'] === 'new-person')[0];
  out.suZeroProjectsHasForm = Boolean(panelZero);
  out.suZeroProjectsHasAddToProject = Boolean(panelZero && panelZero.querySelector('#u-project'));
});

// -- 5. Bounded union (55 projects -> 50 reads, concurrency <= 6, truncation notice) ---------------------------
await section('boundedUnion55', async () => {
  if (!peopleView) throw new Error('people.js not present');
  const h = makeHarness({ su: false, projects: PROJECTS_55, delayMs: 8 });
  const page = await peopleView.list(h.ctx);
  // Wait for 50 reads at concurrency <= 6 (~9 batches * 8ms = ~80ms)
  for (let i = 0; i < 30; i += 1) {
    if (page.all((e) => e.attributes['data-people-table'] !== undefined).length) break;
    await settle();
  }
  await settle();
  const memberGets = h.calls.filter(([m, p]) => m === 'GET' && /^\/v1\/projects\/[^/]+\/members$/.test(p));
  const accountGets = h.calls.filter(([m, p]) => m === 'GET' && p === '/v1/accounts');
  const trunc = page.all((e) => e.attributes['data-people-truncated'] === 'true')[0] || null;
  out.bounded55 = {
    memberReadCount: memberGets.length,
    accountReadCount: accountGets.length,
    maxInFlight: h.getMaxInFlight(),
    truncatedText: trunc ? trunc.textContent.trim() : null,
    rowCount: tableRows(page).length,
  };
});

// -- 6. Paged members (next_cursor not followed) + Failed project read (GO Condition 3) -----------------------
await section('pagedAndFailed', async () => {
  if (!peopleView) throw new Error('people.js not present');
  // Paged Alpha
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2, pagedPids: ['alpha'] });
    const page = await peopleView.list(h.ctx);
    await settle(); await settle();
    const alphaGets = h.calls.filter(([m, p]) => m === 'GET' && p === '/v1/projects/alpha/members');
    const notice = page.all((e) => e.attributes['data-people-paged'] === 'true')[0] || null;
    out.paged = {
      alphaReadCount: alphaGets.length,
      cursorSent: alphaGets.some(([, , , qs]) => qs.includes('cursor')),
      noticeText: notice ? notice.textContent.trim() : null,
      rowCount: tableRows(page).length,
    };
  }
  // Failed Beta while Alpha succeeds
  {
    const h = makeHarness({ su: false, projects: PROJECTS_2, failPids: ['beta'] });
    const page = await peopleView.list(h.ctx);
    await settle(); await settle();
    const notice = page.all((e) => e.attributes['data-people-failed'] === 'true')[0] || null;
    out.failed = {
      noticeText: notice ? notice.textContent.trim() : null,
      rowIds: personIds(page),
    };
  }
});

// -- 7. /admin/users keeps Reset, Disable, grants, policy; removes New account (GO Condition 4) ----------------
await section('adminUsers', async () => {
  const h = makeHarness({ su: true, projects: PROJECTS_2 });
  const page = await admin.users(h.ctx);
  await settle(); await settle();
  const headings = page.all((e) => e.tagName === 'H2').map((e) => e.textContent.trim());
  const buttons = page.all((e) => e.tagName === 'BUTTON').map((b) => b.textContent.trim());
  const ledeLinks = page.all((e) => e.tagName === 'A').map((a) => [a.attributes.href, a.textContent.trim()]);
  out.adminUsers = {
    title: titleOf(page),
    headings,
    hasNewAccountForm: Boolean(page.querySelector('#u-username')),
    hasResetButton: buttons.includes('Reset password'),
    hasDisableButton: buttons.includes('Disable'),
    hasGrants: Boolean(page.querySelector('#project-grants')),
    hasAgentPolicy: headings.includes('Agent credential policy'),
    linksToPeople: ledeLinks.filter(([href]) => href === '#/people'),
  };
});

console.log(JSON.stringify(out));
