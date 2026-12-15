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

// -- 8. Slice 4 r2: router- and form-driven checks for F01-F10 -------------------------------------------------
const r2Turn = () => new Promise((done) => setImmediate(done));
const r2Gate = () => {
  let release;
  const promise = new Promise((done) => { release = done; });
  return { promise, release };
};
const r2Ok = (data) => ({ status: 200, data });
const r2Fail = (status, message = 'Fixture read or write refused') => ({ status, data: { error: { message } } });
const r2Proj = (id) => ({ id, name: 'Project ' + id, role: 'owner', archived: false, usable: true });
const r2Member = (id, fields = {}) => ({ user_id: id, username: id, display_name: id, role: 'viewer', ...fields });
const r2Page = (id) => r2Ok({ items: [r2Member(id)] });
const r2Attr = (root, key, value) => root.all((el) => (value === undefined
  ? key in el.attributes : el.attributes[key] === value));
const r2Rows = (root) => r2Attr(root, 'data-person').map((el) => el.attributes['data-person']);
const r2Msg = (root, key) => (r2Attr(root, key)[0] ? r2Attr(root, key)[0].textContent : null);
const r2Filter = (root, key) => r2Attr(root, 'data-people-filter', key)[0] || null;
const r2Toasts = () => document.body.all((el) => el.className === 'toast' || el.className.startsWith('toast ')).map((e) => e.textContent);

async function r2Choose(root, key, value) {
  const el = r2Filter(root, key);
  if (!el) return false;
  el.value = value;
  await el.dispatch(key === 'q' ? 'input' : 'change');
  await r2Turn();
  return true;
}

async function r2Boot({
  ids = ['a', 'b'], su = false, hash = '#/people', remembered = null,
  projectsError = null, projectsFn = null,
  read = r2Page, accounts = () => r2Ok({ items: [] }), write = null,
  extraOptions = {},
} = {}) {
  location.hash = hash;
  const calls = [];
  let inFlight = 0;
  let peak = 0;
  const storage = new Storage();
  if (remembered) routes.rememberProject(storage, 'tester', remembered);
  const root = document.createElement('div');
  document.body.appendChild(root);
  const transport = async (method, path, headers, body) => {
    const url = new URL(path, 'http://fixture.invalid');
    const p = url.pathname;
    const parsedBody = body ? JSON.parse(body) : null;
    calls.push([method, path, parsedBody, headers ? { ...headers } : {}]);
    if (method !== 'GET') return write ? write(method, p, parsedBody, headers || {}) : r2Ok({});
    if (p === '/v1/sessions/current') return r2Ok({ user: { id: 'tester', superuser: su }, csrf_token: 'fixture' });
    if (p === '/v1/projects') {
      if (projectsFn) return projectsFn();
      return projectsError ? r2Fail(projectsError) : r2Ok({ items: ids.map(r2Proj) });
    }
    if (p === '/v1/accounts') return accounts();
    const details = /^\/v1\/projects\/([^/]+)$/.exec(p);
    if (details) return r2Ok({ ...r2Proj(details[1]), role: 'viewer' });
    const match = /^\/v1\/projects\/([^/]+)\/members$/.exec(p);
    if (match) {
      peak = Math.max(++inFlight, peak);
      try { return await read(match[1]); } finally { inFlight -= 1; }
    }
    return r2Ok({ items: [] });
  };
  const ctx = await app.start(root, { storage, transport, ...extraOptions });
  await r2Turn();
  return {
    root, calls, ctx,
    peak: () => peak,
    reads: () => calls.filter(([m, p]) => m === 'GET' && p.includes('/members')),
  };
}

// F01: create form captures project and role at submission even if controls change during pending POST
await section('r2_f01_capturedCreate', async () => {
  const wait = r2Gate();
  let made = false;
  const f = await r2Boot({
    su: true,
    accounts: () => r2Ok({ items: made ? [{ id: 'new', username: 'new', display_name: 'New Person', disabled: false }] : [] }),
    read: () => r2Ok({ items: [] }),
    write: async (m) => {
      if (m === 'POST') { await wait.promise; made = true; return r2Ok({ id: 'new', username: 'new', display_name: 'New Person' }); }
      return r2Ok({});
    },
  });
  const toastsBefore = r2Toasts().length;
  await r2Attr(f.root, 'data-action', 'new-person')[0].dispatch('click');
  f.root.querySelector('#u-username').value = 'new';
  f.root.querySelector('#u-name').value = 'New Person';
  const select = f.root.querySelector('#u-project');
  select.value = 'a';
  await select.dispatch('change');
  f.root.querySelector('#u-role').value = 'viewer';
  const submit = f.root.querySelector('form').dispatch('submit');
  select.value = 'b';
  await select.dispatch('change');
  f.root.querySelector('#u-role').value = 'owner';
  wait.release();
  await submit;
  await settle();
  const puts = f.calls.filter(([m]) => m === 'PUT').map(([m, p, b]) => [m, p, b]);
  out.r2F01 = {
    puts,
    addedToasts: r2Toasts().slice(toastsBefore),
    rows: r2Rows(f.root),
  };
});

// F02: late async continuations under a later user's session never call GET /v1/accounts or PUT members
await section('r2_f02_continuationGuard', async () => {
  // (a) account-only POST held across signOut -> regular user signIn -> /people
  const reply1 = r2Gate();
  let signedInAs1 = 'superuser';
  const accountGets1 = [];
  const f1 = await r2Boot({
    su: true,
    ids: ['a'],
    accounts: () => {
      accountGets1.push(signedInAs1);
      return signedInAs1 === 'superuser' ? r2Ok({ items: [] }) : r2Fail(403);
    },
    read: (id) => r2Page(id),
    write: async (method, path) => {
      if (path === '/v1/accounts') { await reply1.promise; return r2Ok({ id: 'created' }); }
      if (method === 'DELETE') { signedInAs1 = null; return r2Ok({}); }
      if (path === '/v1/sessions') {
        signedInAs1 = 'member';
        return r2Ok({ user: { id: 'fixture-member', superuser: false }, session: { csrf_token: 'fixture' } });
      }
      return r2Ok({});
    },
  });
  await settle();
  f1.root.querySelector('#u-username').value = 'created';
  const submitted1 = f1.root.querySelector('form').dispatch('submit');
  await f1.ctx.signOut();
  f1.root.querySelector('#username').value = 'fixture-member';
  f1.root.querySelector('#password').value = 'fixture';
  await f1.root.querySelector('form').dispatch('submit');
  f1.ctx.go('/people');
  await settle();
  reply1.release();
  await submitted1;
  await settle();

  // (b) account + project POST held across signOut -> regular user signIn -> /people must NOT issue PUT member either
  const reply2 = r2Gate();
  let signedInAs2 = 'superuser';
  const accountGets2 = [];
  const memberPuts2 = [];
  const f2 = await r2Boot({
    su: true,
    ids: ['a'],
    accounts: () => {
      accountGets2.push(signedInAs2);
      return signedInAs2 === 'superuser' ? r2Ok({ items: [] }) : r2Fail(403);
    },
    read: (id) => r2Page(id),
    write: async (method, path) => {
      if (path === '/v1/accounts') { await reply2.promise; return r2Ok({ id: 'created2' }); }
      if (method === 'PUT' && path.includes('/members/')) { memberPuts2.push([signedInAs2, path]); return r2Fail(403); }
      if (method === 'DELETE') { signedInAs2 = null; return r2Ok({}); }
      if (path === '/v1/sessions') {
        signedInAs2 = 'member';
        return r2Ok({ user: { id: 'fixture-member', superuser: false }, session: { csrf_token: 'fixture' } });
      }
      return r2Ok({});
    },
  });
  await settle();
  f2.root.querySelector('#u-username').value = 'created2';
  const sel2 = f2.root.querySelector('#u-project');
  sel2.value = 'a';
  await sel2.dispatch('change');
  f2.root.querySelector('#u-role').value = 'viewer';
  const submitted2 = f2.root.querySelector('form').dispatch('submit');
  await f2.ctx.signOut();
  f2.root.querySelector('#username').value = 'fixture-member';
  f2.root.querySelector('#password').value = 'fixture';
  await f2.root.querySelector('form').dispatch('submit');
  f2.ctx.go('/people');
  await settle();
  reply2.release();
  await submitted2;
  await settle();

  out.r2F02 = {
    accountGets1,
    currentRows1: r2Rows(f1.root),
    accountGets2,
    memberPuts2,
    currentRows2: r2Rows(f2.root),
  };
});

// F03: membership step 2 outcomes (definite refusal 403; uncertain 503 with retry-alone and check-alone)
await section('r2_f03_membershipOutcome', async () => {
  // 403 definite refusal
  let made403 = false;
  const f403 = await r2Boot({
    su: true,
    accounts: () => r2Ok({ items: made403 ? [{ id: 'u403', username: 'alice403', display_name: 'Alice Refused', disabled: false }] : [] }),
    read: () => r2Ok({ items: [] }),
    write: async (m) => {
      if (m === 'POST') { made403 = true; return r2Ok({ id: 'u403', username: 'alice403', display_name: 'Alice Refused' }); }
      return r2Fail(403, 'Not allowed to add members to Project a');
    },
  });
  const toastsBefore403 = r2Toasts().length;
  f403.root.querySelector('#u-username').value = 'alice403';
  f403.root.querySelector('#u-name').value = 'Alice Refused';
  f403.root.querySelector('#u-project').value = 'a';
  await f403.root.querySelector('#u-project').dispatch('change');
  f403.root.querySelector('#u-role').value = 'viewer';
  await f403.root.querySelector('form').dispatch('submit');
  await settle();
  const res403 = {
    posts: f403.calls.filter(([m]) => m === 'POST').length,
    puts: f403.calls.filter(([m]) => m === 'PUT').map(([m, p, b]) => [m, p, b]),
    pageAlerts: r2Attr(f403.root, 'role', 'alert').map((e) => e.textContent),
    hasRetryBtn: r2Attr(f403.root, 'data-action', 'retry-membership').length > 0,
    addedToasts: r2Toasts().slice(toastsBefore403),
    rows: r2Rows(f403.root),
  };

  // 503 uncertain -> retry THAT membership alone (reusing idempotency key, never re-POSTing account)
  let made503 = false;
  let putAttempt503 = 0;
  const f503 = await r2Boot({
    su: true,
    accounts: () => r2Ok({ items: made503 ? [{ id: 'u503', username: 'bob503', display_name: 'Bob Uncertain', disabled: false }] : [] }),
    read: (id) => (id === 'a' && putAttempt503 >= 2
      ? r2Ok({ items: [r2Member('u503', { username: 'bob503', display_name: 'Bob Uncertain', role: 'viewer' })] })
      : r2Ok({ items: [] })),
    write: async (m) => {
      if (m === 'POST') { made503 = true; return r2Ok({ id: 'u503', username: 'bob503', display_name: 'Bob Uncertain' }); }
      putAttempt503 += 1;
      if (putAttempt503 === 1) return r2Fail(503, 'Temporary outage');
      return r2Ok({ ok: true });
    },
  });
  const toastsBefore503 = r2Toasts().length;
  f503.root.querySelector('#u-username').value = 'bob503';
  f503.root.querySelector('#u-name').value = 'Bob Uncertain';
  f503.root.querySelector('#u-project').value = 'a';
  await f503.root.querySelector('#u-project').dispatch('change');
  f503.root.querySelector('#u-role').value = 'viewer';
  await f503.root.querySelector('form').dispatch('submit');
  await settle();
  const alertsBeforeRetry = r2Attr(f503.root, 'role', 'alert').map((e) => e.textContent);
  const toastsAfter503 = r2Toasts().slice(toastsBefore503);
  const retryBtn = r2Attr(f503.root, 'data-action', 'retry-membership')[0] || null;
  const checkBtnPresent = r2Attr(f503.root, 'data-action', 'check-membership').length > 0;
  if (retryBtn) {
    await retryBtn.dispatch('click');
    await settle();
  }
  const puts503 = f503.calls.filter(([m]) => m === 'PUT');
  const res503Retry = {
    alertsBeforeRetry,
    toastsAfter503,
    hadRetryBtn: Boolean(retryBtn),
    hadCheckBtn: checkBtnPresent,
    postsAfterRetry: f503.calls.filter(([m]) => m === 'POST').length,
    putsAfterRetry: puts503.map(([m, p, b]) => [m, p, b]),
    idempotencyKeysMatch: puts503.length === 2
      && Boolean(puts503[0][3]['Idempotency-Key'])
      && puts503[0][3]['Idempotency-Key'] === puts503[1][3]['Idempotency-Key'],
    alertsAfterRetry: r2Attr(f503.root, 'role', 'alert').map((e) => e.textContent),
  };

  // 503 uncertain -> check membership alone (confirms already committed without re-POST or re-PUT)
  let madeChk = false;
  let committedChk = false;
  const fChk = await r2Boot({
    su: true,
    accounts: () => r2Ok({ items: madeChk ? [{ id: 'uchk', username: 'cara503', display_name: 'Cara Check', disabled: false }] : [] }),
    read: (id) => (id === 'a' && committedChk
      ? r2Ok({ items: [r2Member('uchk', { username: 'cara503', display_name: 'Cara Check', role: 'viewer' })] })
      : r2Ok({ items: [] })),
    write: async (m) => {
      if (m === 'POST') { madeChk = true; return r2Ok({ id: 'uchk', username: 'cara503', display_name: 'Cara Check' }); }
      committedChk = true;
      return r2Fail(503, 'Connection lost after write');
    },
  });
  fChk.root.querySelector('#u-username').value = 'cara503';
  fChk.root.querySelector('#u-name').value = 'Cara Check';
  fChk.root.querySelector('#u-project').value = 'a';
  await fChk.root.querySelector('#u-project').dispatch('change');
  fChk.root.querySelector('#u-role').value = 'viewer';
  await fChk.root.querySelector('form').dispatch('submit');
  await settle();
  const checkBtn = r2Attr(fChk.root, 'data-action', 'check-membership')[0] || null;
  if (checkBtn) {
    await checkBtn.dispatch('click');
    await settle();
  }
  const res503Check = {
    hadCheckBtn: Boolean(checkBtn),
    postsAfterCheck: fChk.calls.filter(([m]) => m === 'POST').length,
    putsAfterCheck: fChk.calls.filter(([m]) => m === 'PUT').length,
    alertsAfterCheck: r2Attr(fChk.root, 'role', 'alert').map((e) => e.textContent),
    outcomeText: r2Msg(fChk.root, 'data-new-person-outcome'),
  };

  out.r2F03 = { res403, res503Retry, res503Check };
});

// F04: load ownership, progressive rows while peer stalls, deadline, page-wide cap <= 6, older load ignored
await section('r2_f04_loadOwnership', async () => {
  // (a1) completed rows show immediately while peer stalls
  const hang = r2Gate();
  const fa = await r2Boot({ read: (id) => (id === 'a' ? hang.promise : r2Page(id)) });
  await r2Choose(fa.root, 'project', 'b');
  const rowsWhilePending = r2Rows(fa.root);
  const loadingTextWhilePending = fa.root.textContent.includes('Loading people');
  hang.release(r2Page('old'));
  await r2Turn();
  const rowsAfterRelease = r2Rows(fa.root);

  // (a2) deadline turns a stalled read into the existing per-project failure notice
  const stall = r2Gate();
  const fd = await r2Boot({
    read: (id) => (id === 'a' ? stall.promise : r2Page(id)),
    extraOptions: { memberReadTimeoutMs: 40 },
  });
  await pause(120);
  const deadlineRows = r2Rows(fd.root);
  const deadlineFailed = r2Msg(fd.root, 'data-people-failed');
  const deadlineBusy = r2Attr(fd.root, 'aria-busy', 'true').length;
  stall.release(r2Page('late'));
  await r2Turn();

  // (b) navigate away and return keeps peak <= 6 and stops superseded work
  const wait = r2Gate();
  let old = true;
  const ids10 = Array.from({ length: 10 }, (_, i) => 'n' + i);
  const fb = await r2Boot({
    ids: ids10,
    read: async (id) => {
      const tag = old ? 'old-' : 'new-';
      await wait.promise;
      return r2Page(tag + id);
    },
  });
  const readsBeforeLeave = fb.reads().length;
  fb.ctx.go('/missing-fixture-route');
  await r2Turn();
  old = false;
  fb.ctx.go('/people');
  await r2Turn();
  const peakOnReturn = fb.peak();
  wait.release();
  await settle();
  const fbRows = r2Rows(fb.root);

  // (c) older initial load finishing after post-create refresh does not overwrite newer rows
  const waitC = r2Gate();
  let accountsReads = 0;
  const fc = await r2Boot({
    su: true,
    ids: ['a'],
    accounts: () => r2Ok({ items: ++accountsReads === 1 ? [] : [{ id: 'new', username: 'new', display_name: 'new' }] }),
    read: () => (accountsReads === 1 ? waitC.promise : r2Ok({ items: [] })),
    write: () => r2Ok({ id: 'new', username: 'new', display_name: 'new' }),
  });
  fc.root.querySelector('#u-username').value = 'new';
  await fc.root.querySelector('form').dispatch('submit');
  await settle();
  const afterCreate = r2Rows(fc.root);
  waitC.release(r2Ok({ items: [] }));
  await settle();
  const afterOlderRead = r2Rows(fc.root);

  out.r2F04 = {
    rowsWhilePending,
    loadingTextWhilePending,
    rowsAfterRelease,
    deadlineRows,
    deadlineFailed,
    deadlineBusy,
    readsBeforeLeave,
    peakOnReturn,
    totalReadsB: fb.reads().length,
    visibleB: fbRows,
    afterCreate,
    afterOlderRead,
  };
});

// F05 + F10: exact 50 has no cut notice; 51-project unread selection shows 'not loaded here' with link and is stable on reload
await section('r2_f05_f10_boundaryAndUnread', async () => {
  // Exact 50 projects -> 50 reads, peak <= 6, NO truncation notice (kills R_exact50_false_cut)
  const ids50 = Array.from({ length: 50 }, (_, i) => 'p' + (i + 1));
  const f50 = await r2Boot({ ids: ids50, read: async (id) => { await r2Turn(); return r2Page(id); } });
  for (let i = 0; i < 60; i += 1) {
    if (r2Attr(f50.root, 'data-people-table').length) break;
    await r2Turn();
  }
  const exact50 = {
    reads: f50.reads().length,
    peak: f50.peak(),
    truncated: Boolean(r2Msg(f50.root, 'data-people-truncated')),
    rows: r2Rows(f50.root).length,
  };

  // 51 projects -> p1..p50 loaded, choosing p51 adds 0 reads, shows 'not loaded here' + link, no count, and reload is identical
  const ids51 = Array.from({ length: 51 }, (_, i) => 'p' + (i + 1));
  const f51 = await r2Boot({ ids: ids51, read: async (id) => { await r2Turn(); return r2Page(id); } });
  for (let i = 0; i < 60; i += 1) {
    if (r2Attr(f51.root, 'data-people-table').length) break;
    await r2Turn();
  }
  const callsBeforeSelect = f51.calls.length;
  await r2Choose(f51.root, 'project', 'p51');
  const addedCalls = f51.calls.length - callsBeforeSelect;
  const hashAtCut = location.hash;
  const beforeReload = {
    count: r2Msg(f51.root, 'data-people-count'),
    rows: r2Rows(f51.root),
    unreadText: r2Msg(f51.root, 'data-people-unread'),
    unreadLinks: r2Attr(f51.root, 'data-people-unread')[0]
      ? r2Attr(f51.root, 'data-people-unread')[0].all((e) => e.tagName === 'A').map((a) => a.attributes.href)
      : [],
  };

  const fresh51 = await r2Boot({ ids: ids51, hash: hashAtCut, read: async (id) => { await r2Turn(); return r2Page(id); } });
  for (let i = 0; i < 60; i += 1) {
    if (fresh51.reads().length >= 50 && (r2Attr(fresh51.root, 'data-people-unread').length || r2Attr(fresh51.root, 'data-people-table').length)) break;
    await r2Turn();
  }
  const omittedAfterReload = ids51.filter((id) => !fresh51.reads().some(([, p]) => p.includes('/' + id + '/')));
  const afterReload = {
    reads: fresh51.reads().length,
    omittedAfterReload,
    count: r2Msg(fresh51.root, 'data-people-count'),
    rows: r2Rows(fresh51.root),
    unreadText: r2Msg(fresh51.root, 'data-people-unread'),
    unreadLinks: r2Attr(fresh51.root, 'data-people-unread')[0]
      ? r2Attr(fresh51.root, 'data-people-unread')[0].all((e) => e.tagName === 'A').map((a) => a.attributes.href)
      : [],
  };
  out.r2F05 = { exact50, addedCalls, hashAtCut, beforeReload, afterReload };
});

// F06: project index 503 shows failure with retry and no count, then recovers on retry
await section('r2_f06_projectIndexFailure', async () => {
  let failProjects = true;
  const f = await r2Boot({
    ids: ['a', 'b'],
    projectsFn: () => (failProjects ? r2Fail(503, 'Directory down') : r2Ok({ items: ['a', 'b'].map(r2Proj) })),
    read: (id) => r2Page(id),
  });
  await settle();
  const whileFailed = {
    projectsRead: f.ctx.projectsRead,
    count: r2Msg(f.root, 'data-people-count'),
    alerts: r2Attr(f.root, 'role', 'alert').map((e) => e.textContent),
    hasEmptyCopy: f.root.textContent.includes('No matching people'),
    hasRetryBtn: r2Attr(f.root, 'data-action', 'retry-projects').length > 0,
  };
  failProjects = false;
  const retryBtn = r2Attr(f.root, 'data-action', 'retry-projects')[0] || null;
  if (retryBtn) {
    await retryBtn.dispatch('click');
    await settle();
  }
  const afterRetry = {
    projectsRead: f.ctx.projectsRead,
    alerts: r2Attr(f.root, 'role', 'alert').map((e) => e.textContent),
    rows: r2Rows(f.root),
    count: r2Msg(f.root, 'data-people-count'),
  };
  out.r2F06 = { whileFailed, afterRetry };
});

// F07: paged notice truthfully describes first-page limit in both places without following cursors
await section('r2_f07_pagedNotice', async () => {
  const items = Array.from({ length: 100 }, (_, i) => r2Member('person' + i));
  const f = await r2Boot({ ids: ['paged'], read: () => r2Ok({ items, next_cursor: 'page2', total: 101 }) });
  await settle();
  out.r2F07 = {
    notice: r2Msg(f.root, 'data-people-paged'),
    reads: f.reads().length,
    cursorSent: f.calls.some(([, p]) => p.includes('cursor=')),
  };
});

// F08: project ID 'all' encoded distinctly while keeping ?project=all override; unlisted hash shows unavailable
await section('r2_f08_filterValues', async () => {
  // (a) project id 'all'
  const fAll = await r2Boot({ ids: ['all', 'b'] });
  const options = r2Filter(fAll.root, 'project').all((e) => e.tagName === 'OPTION').map((o) => [o.value, o.textContent.trim()]);
  const specificAllOpt = options.find(([v, label]) => v !== 'all' && label.includes('Project all')) || null;
  let specificRows = null;
  let specificShowing = null;
  let specificHash = null;
  let reloadedRows = null;
  let reloadedShowing = null;
  if (specificAllOpt) {
    await r2Choose(fAll.root, 'project', specificAllOpt[0]);
    specificRows = r2Rows(fAll.root);
    specificShowing = r2Msg(fAll.root, 'data-showing');
    specificHash = location.hash;
    const reloaded = await r2Boot({ ids: ['all', 'b'], hash: specificHash });
    reloadedRows = r2Rows(reloaded.root);
    reloadedShowing = r2Msg(reloaded.root, 'data-showing');
  }
  // public ?project=all override with remembered project still works
  const fOverride = await r2Boot({ ids: ['all', 'b'], remembered: 'b', hash: '#/people?project=all' });

  // (b) unlisted project ID in hash
  const fUnlisted = await r2Boot({ ids: ['a', 'b'], hash: '#/people?project=unlisted' });
  const unlistedReads = fUnlisted.reads().map(([, p]) => p);
  const unlistedBefore = {
    showing: r2Msg(fUnlisted.root, 'data-showing'),
    dropdown: r2Filter(fUnlisted.root, 'project').value,
    count: r2Msg(fUnlisted.root, 'data-people-count'),
    unavailableText: r2Msg(fUnlisted.root, 'data-people-unavailable'),
    reads: unlistedReads,
  };
  const callsBeforeClear = fUnlisted.calls.length;
  const clearBtn = r2Attr(fUnlisted.root, 'data-action', 'show-all')[0]
    || r2Attr(fUnlisted.root, 'data-action', 'show-all-unavailable')[0] || null;
  if (clearBtn) {
    await clearBtn.dispatch('click');
    await r2Turn();
  }
  const unlistedAfter = {
    rows: r2Rows(fUnlisted.root),
    showing: r2Msg(fUnlisted.root, 'data-showing'),
    addedCalls: fUnlisted.calls.length - callsBeforeClear,
  };

  out.r2F08 = {
    optionValues: options.map(([v]) => v),
    specificAllValue: specificAllOpt ? specificAllOpt[0] : null,
    specificRows,
    specificShowing,
    specificHash,
    reloadedRows,
    reloadedShowing,
    overrideRows: r2Rows(fOverride.root),
    overrideShowing: r2Msg(fOverride.root, 'data-showing'),
    unlistedBefore,
    unlistedAfter,
  };
});

// F09 + F10: focused Showing 'change' control survives read completion, and clicking 'change' focuses project selector
await section('r2_f09_f10_focus', async () => {
  const wait = r2Gate();
  const f = await r2Boot({ hash: '#/people?role=viewer', read: () => wait.promise });
  const button = r2Attr(f.root, 'data-action', 'change-filters')[0];
  button.focus();
  wait.release(r2Page('test'));
  await settle();
  const retained = f.root.all((el) => el === button).length > 0;
  const activeStayedOnButton = document.activeElement === button;
  await button.dispatch('click');
  const activeMovedToProjectSelect = document.activeElement === r2Filter(f.root, 'project');
  out.r2F09 = {
    retained,
    activeStayedOnButton,
    activeMovedToProjectSelect,
  };
});

console.log(JSON.stringify(out));
