// Installation People tab (kittrial-5bb.522 slice 4; docs/design/PROJECT_CROSS_SECTION_DESIGN.md §3.1, §6, §7, §8 Q2).
// View-only universe over existing routes:
// - Superuser: GET /v1/accounts joined with each project's GET /v1/projects/{pid}/members (bounded to 50 projects).
// - Non-superuser: client-side union of GET /v1/projects/{pid}/members over ctx.projects (bounded to 50 projects,
//   max 6 in flight); NEVER calls GET /v1/accounts.
// Roles are never changed here: the Projects column links to each project's People section (#/p/{pid}/people).
// "New person" (superuser only) lives here, and its optional "Add to project" calls setProjectMember (one-route rule (a)).
import { h, toast } from '../dom.js';
import { pageHead, empty, field, setFieldError, formValues, act, errorState, loading, describe } from '../ui.js';
import { isOwner, ROLE_NAMES, setProjectMember } from './project.js';

export const MAX_PEOPLE_PROJECTS = 50;
export const MAX_CONCURRENT_MEMBER_READS = 6;
export const MEMBER_READ_TIMEOUT_MS = 15000;
export const PEOPLE_FILTER_KEYS = ['project', 'role', 'active', 'q'];

const ALL = 'all';
const ALL_PROJECTS = null;
const PROJECT_ID_PREFIX = 'id:';
const ANY = 'any';
const VALID_ROLES = ROLE_NAMES.map(([r]) => r);

export function encodeProjectFilter(pid) {
  if (pid === ALL_PROJECTS || pid === undefined) return ALL;
  const text = String(pid);
  if (text === ALL || text.startsWith(PROJECT_ID_PREFIX)) return PROJECT_ID_PREFIX + text;
  return text;
}

export function decodeProjectFilter(raw) {
  if (raw === null || raw === undefined || raw === '' || raw === ALL) return ALL_PROJECTS;
  const text = String(raw);
  if (text.startsWith(PROJECT_ID_PREFIX)) return text.slice(PROJECT_ID_PREFIX.length);
  return text;
}

export function readPeopleFilters(query, { remembered = null, held = [] } = {}) {
  const get = (k) => {
    const v = query && typeof query.get === 'function' ? query.get(k) : null;
    return v === null || v === '' ? null : v;
  };
  const rawProject = get('project');
  const project = rawProject !== null
    ? decodeProjectFilter(rawProject)
    : (remembered && held.includes(remembered) ? remembered : ALL_PROJECTS);
  const rawRole = get('role');
  const role = VALID_ROLES.includes(rawRole) ? rawRole : ANY;
  const rawActive = get('active');
  const active = ['yes', 'no'].includes(rawActive) ? rawActive : ANY;
  const q = get('q') || '';
  return { project, role, active, q };
}

export function peopleFilterQuery(f, { remembered = null } = {}) {
  const params = {};
  if (f.project !== ALL_PROJECTS || remembered) params.project = encodeProjectFilter(f.project);
  if (f.role !== ANY) params.role = f.role;
  if (f.active !== ANY) params.active = f.active;
  if (f.q && f.q.trim()) params.q = f.q.trim();
  return params;
}

export function selectProjectsForPeople(projects) {
  const list = Array.isArray(projects) ? projects.slice() : [];
  const selected = list.slice(0, MAX_PEOPLE_PROJECTS);
  return {
    selected,
    truncated: list.length > MAX_PEOPLE_PROJECTS,
    totalProjects: list.length,
  };
}

export function filterPeople(items, f) {
  const q = (f.q || '').trim().toLowerCase();
  return (items || []).filter((person) => {
    if (f.project !== ALL_PROJECTS) {
      const membership = person.projects.find((p) => p.id === f.project);
      if (!membership) return false;
      if (f.role !== ANY && membership.role !== f.role) return false;
    } else if (f.role !== ANY) {
      if (!person.projects.some((p) => p.role === f.role)) return false;
    }
    // GO condition 1: Active acts only on known values; rows whose status is unknown are NEVER hidden.
    if (f.active === 'yes' && person.active === 'no') return false;
    if (f.active === 'no' && person.active === 'yes') return false;
    if (q) {
      const hay = `${person.display_name || ''} ${person.username || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

export function showingParts(f, { projectName = (pid) => pid, isUnlisted = false } = {}) {
  const parts = [];
  if (f.project !== ALL_PROJECTS) parts.push(isUnlisted ? `Project unavailable (${f.project})` : projectName(f.project));
  if (f.role !== ANY) parts.push(`role: ${f.role}`);
  if (f.active === 'yes') parts.push('active');
  if (f.active === 'no') parts.push('disabled');
  if (f.q && f.q.trim()) parts.push(`matching “${f.q.trim()}”`);
  return parts;
}

export function countLine(rows, f, { projectName = (pid) => pid } = {}) {
  const n = rows.length;
  let text = `${n} ${n === 1 ? 'person' : 'people'}`;
  if (f.project !== ALL_PROJECTS) text += ` in ${projectName(f.project)}`;
  if (f.role !== ANY) text += ` (${f.role})`;
  if (f.active === 'yes') text += ' (active)';
  if (f.active === 'no') text += ' (disabled)';
  if (f.q && f.q.trim()) text += ` matching “${f.q.trim()}”`;
  const unknown = rows.filter((p) => p.active === 'unknown').length;
  if (unknown > 0) text += `, ${unknown} with unknown status`;
  return text;
}

const apiPools = new WeakMap();

function createMemberPool() {
  let inFlight = 0;
  let activeController = null;
  const queue = [];

  const drain = () => {
    while (inFlight < MAX_CONCURRENT_MEMBER_READS && queue.length) {
      const job = queue.shift();
      if (job.isCancelled()) {
        job.resolve(null);
        continue;
      }
      inFlight += 1;
      let released = false;
      const release = () => {
        if (released) return;
        released = true;
        inFlight -= 1;
        drain();
      };
      Promise.resolve().then(() => job.run(release)).then(job.resolve, job.reject);
    }
  };

  return {
    replaceController(next) {
      if (activeController && activeController !== next && !activeController.signal.aborted) {
        try { activeController.abort(); } catch { /* ignore */ }
      }
      activeController = next;
    },
    clearController(ctrl) {
      if (activeController === ctrl) activeController = null;
    },
    schedule(isCancelled, run) {
      return new Promise((resolve, reject) => {
        if (isCancelled()) { resolve(null); return; }
        queue.push({ isCancelled, run, resolve, reject });
        drain();
      });
    },
  };
}

function getMemberPool(api) {
  if (!api || typeof api !== 'object') return createMemberPool();
  let pool = apiPools.get(api);
  if (!pool) {
    pool = createMemberPool();
    apiPools.set(api, pool);
  }
  return pool;
}

function readMembersWithDeadline(ctx, pid, timeoutMs, loadSignal, releaseSlot) {
  const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
  let timer = null;
  let settled = false;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  return new Promise((resolve, reject) => {
    const onLoadAbort = () => {
      clearTimer();
      if (ctrl && !ctrl.signal.aborted) {
        try { ctrl.abort(); } catch { /* ignore */ }
      }
      if (!settled) {
        settled = true;
        const err = new Error('Member read superseded');
        err.name = 'AbortError';
        err.superseded = true;
        reject(err);
      }
    };

    if (loadSignal) {
      if (loadSignal.aborted) {
        onLoadAbort();
        releaseSlot();
        return;
      }
      loadSignal.addEventListener('abort', onLoadAbort, { once: true });
    }

    const detach = () => {
      clearTimer();
      if (loadSignal) loadSignal.removeEventListener('abort', onLoadAbort);
    };

    if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
      timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        detach();
        if (ctrl && !ctrl.signal.aborted) {
          try { ctrl.abort(); } catch { /* ignore */ }
        }
        releaseSlot();
        const err = new Error('Member read timed out');
        err.name = 'TimeoutError';
        reject(err);
      }, timeoutMs);
    }

    Promise.resolve()
      .then(() => ctx.api.members(pid, ctrl ? { signal: ctrl.signal } : undefined))
      .then((data) => {
        releaseSlot();
        if (settled) return;
        settled = true;
        detach();
        resolve(data);
      }, (err) => {
        releaseSlot();
        if (settled) return;
        settled = true;
        detach();
        reject(err);
      });
  });
}

function mergePeople({ accounts, memberResults }) {
  const byId = new Map();
  const ensure = (id, username, displayName) => {
    let row = byId.get(id);
    if (!row) {
      row = {
        id,
        username: username || '',
        display_name: displayName || username || id,
        projects: [],
        active: 'unknown',
      };
      byId.set(id, row);
    } else {
      if (!row.username && username) row.username = username;
      if ((!row.display_name || row.display_name === row.id) && displayName) row.display_name = displayName;
    }
    return row;
  };

  for (const u of accounts || []) {
    if (!u || !u.id) continue;
    const row = ensure(u.id, u.username, u.display_name);
    if (typeof u.disabled === 'boolean') row.active = u.disabled ? 'no' : 'yes';
  }

  for (const entry of memberResults || []) {
    if (!entry || entry.failed) continue;
    const { project, items } = entry;
    for (const m of items || []) {
      if (!m || !m.user_id) continue;
      const row = ensure(m.user_id, m.username, m.display_name);
      if (typeof m.disabled === 'boolean') row.active = m.disabled ? 'no' : 'yes';
      if (!row.projects.some((p) => p.id === project.id)) {
        row.projects.push({ id: project.id, name: project.name || project.id, role: m.role });
      }
    }
  }

  const rows = Array.from(byId.values());
  for (const row of rows) {
    row.projects.sort((a, b) => a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
  }
  rows.sort((a, b) => a.display_name.localeCompare(b.display_name) || a.id.localeCompare(b.id));
  return rows;
}

export async function list(ctx) {
  const initialMe = ctx.me || null;
  const viewerId = initialMe && initialMe.id ? initialMe.id : null;
  const su = Boolean(initialMe && initialMe.superuser);
  const view = typeof ctx.currentView === 'function' ? ctx.currentView() : null;
  const isCurrent = () => {
    if (view !== null && typeof ctx.currentView === 'function' && ctx.currentView() !== view) return false;
    if (initialMe) {
      if (!ctx.me) return false;
      if (viewerId !== null && ctx.me.id !== viewerId) return false;
      if (Boolean(ctx.me.superuser) !== su) return false;
    }
    return true;
  };
  const pool = getMemberPool(ctx.api);
  const timeoutMs = (ctx.options && typeof ctx.options.memberReadTimeoutMs === 'number')
    ? ctx.options.memberReadTimeoutMs
    : MEMBER_READ_TIMEOUT_MS;
  let loadSeq = 0;
  let currentController = null;
  const abortCurrentLoad = () => {
    loadSeq += 1;
    if (currentController) {
      const ctrl = currentController;
      currentController = null;
      if (!ctrl.signal.aborted) {
        try { ctrl.abort(); } catch { /* ignore */ }
      }
      pool.clearController(ctrl);
    }
  };
  if (typeof ctx.onLeave === 'function') ctx.onLeave(abortCurrentLoad);

  const remembered = typeof ctx.rememberedProject === 'function' ? ctx.rememberedProject() : null;
  let projects = Array.isArray(ctx.projects) ? ctx.projects : [];
  const projectById = (pid) => projects.find((p) => p.id === pid) || null;
  const projectName = (pid) => (projectById(pid) || {}).name || pid;

  let f = readPeopleFilters(ctx.query, { remembered, held: projects.map((p) => p.id) });
  const initialSelection = selectProjectsForPeople(projects);
  let state = {
    loaded: false,
    accountsLoaded: !su,
    completedCount: 0,
    pendingProjectIds: new Set(),
    loadedProjectIds: new Set(initialSelection.selected.map((p) => p.id)),
    error: null,
    people: [],
    truncated: initialSelection.truncated,
    totalProjects: initialSelection.totalProjects,
    pagedProjects: [],
    failedProjects: [],
  };

  async function retryProjects() {
    if (!isCurrent()) return;
    if (typeof ctx.refreshProjects === 'function') await ctx.refreshProjects();
    if (!isCurrent()) return;
    if (ctx.projectsRead !== false) {
      const beforeToken = typeof ctx.currentView === 'function' ? ctx.currentView() : null;
      if (typeof ctx.render === 'function') {
        ctx.render();
        if (beforeToken !== null && typeof ctx.currentView === 'function' && ctx.currentView() !== beforeToken) return;
      }
      projects = Array.isArray(ctx.projects) ? ctx.projects : [];
      buildFilters();
      load();
      return;
    }
    draw();
  }

  const showingHost = h('div');
  const noticesHost = h('div', { class: 'stack' });
  const filtersHost = h('div');
  const countHost = h('div');
  const tableHost = h('div', { class: 'panel', 'aria-busy': 'true' },
    h('div', { class: 'panel-body' }, loading('Loading people…')));
  let filtersEl = null;

  function setFilters(next) {
    f = { ...f, ...next };
    if (typeof ctx.setQuery === 'function') ctx.setQuery(peopleFilterQuery(f, { remembered }), view);
    draw();
  }

  const isUnlistedProject = () => ctx.projectsRead !== false && f.project !== ALL_PROJECTS && !projectById(f.project);

  const showingTextEl = h('span', { 'data-showing-text': '' });
  const showingChangeBtn = h('button', { type: 'button', class: 'link', 'data-action': 'change-filters', onclick: () => {
    const first = filtersEl && filtersEl.querySelector('select');
    if (first && typeof first.focus === 'function') first.focus();
  } }, 'change');
  const showingAllBtn = h('button', { type: 'button', class: 'link', 'data-action': 'show-all', onclick: () => {
    setFilters({ project: ALL_PROJECTS, role: ANY, active: ANY, q: '' });
    syncFilterControls();
  } }, 'show all projects');
  const showingEl = h('p', { class: 'small', 'data-showing': '' },
    'Showing: ', showingTextEl, ' · ', showingChangeBtn, ' · ', showingAllBtn);

  function renderShowing() {
    const parts = showingParts(f, { projectName, isUnlisted: isUnlistedProject() });
    if (!parts.length) {
      showingHost.replaceChildren();
      return;
    }
    showingTextEl.textContent = parts.join(' · ');
    if (showingHost.firstChild !== showingEl) {
      showingHost.replaceChildren(showingEl);
    }
  }

  function pruneUnlistedOption() {
    if (!filtersEl || isUnlistedProject()) return;
    const stale = filtersEl.all
      ? filtersEl.all((e) => e.tagName === 'OPTION' && e.attributes['data-unlisted-project'] === 'true')
      : Array.from(filtersEl.querySelectorAll('option[data-unlisted-project="true"]'));
    for (const opt of stale) opt.remove();
  }

  function buildFilters() {
    const unlistedOpt = isUnlistedProject()
      ? h('option', { value: encodeProjectFilter(f.project), selected: true, 'data-unlisted-project': 'true' }, `${f.project} (unavailable)`)
      : null;
    const projSelect = h('select', { 'aria-label': 'Filter by project', 'data-people-filter': 'project', onchange: (e) => {
      setFilters({ project: decodeProjectFilter(e.target.value) });
      pruneUnlistedOption();
    } },
      h('option', { value: ALL, selected: f.project === ALL_PROJECTS ? true : null }, 'All projects'),
      unlistedOpt,
      projects.map((p, idx) => h('option', { value: encodeProjectFilter(p.id), selected: f.project === p.id ? true : null },
        idx >= MAX_PEOPLE_PROJECTS ? `${p.name || p.id} (not loaded here)` : (p.name || p.id))));
    const roleSelect = h('select', { 'aria-label': 'Filter by role', 'data-people-filter': 'role', onchange: (e) => setFilters({ role: e.target.value }) },
      h('option', { value: ANY, selected: f.role === ANY ? true : null }, 'Any'),
      ROLE_NAMES.map(([r, label]) => h('option', { value: r, selected: f.role === r ? true : null }, label)));
    const activeSelect = h('select', { 'aria-label': 'Filter by active status', 'data-people-filter': 'active', onchange: (e) => setFilters({ active: e.target.value }) },
      h('option', { value: ANY, selected: f.active === ANY ? true : null }, 'Any'),
      h('option', { value: 'yes', selected: f.active === 'yes' ? true : null }, 'Active (yes)'),
      h('option', { value: 'no', selected: f.active === 'no' ? true : null }, 'Disabled (no)'));
    const searchInput = h('input', {
      type: 'search',
      value: f.q,
      placeholder: 'Search name or username',
      'aria-label': 'Search people',
      'data-people-filter': 'q',
      oninput: (e) => setFilters({ q: e.target.value }),
    });
    filtersEl = h('div', { class: 'filters', 'data-people-filters': '' },
      h('label', { class: 'filter-choice' }, h('span', { class: 'small muted' }, 'Project'), projSelect),
      h('label', { class: 'filter-choice' }, h('span', { class: 'small muted' }, 'Role'), roleSelect),
      h('label', { class: 'filter-choice' }, h('span', { class: 'small muted' }, 'Active'), activeSelect),
      searchInput);
    filtersHost.replaceChildren(filtersEl);
  }

  function syncFilterControls() {
    if (!filtersEl) return;
    pruneUnlistedOption();
    const setVal = (key, val) => {
      const el = filtersEl.all ? filtersEl.all((e) => e.attributes['data-people-filter'] === key)[0]
        : filtersEl.querySelector(`[data-people-filter="${key}"]`);
      if (el) el.value = val;
    };
    setVal('project', encodeProjectFilter(f.project));
    setVal('role', f.role);
    setVal('active', f.active);
    setVal('q', f.q);
  }

  function renderNotices() {
    const nodes = [];
    if (su && ctx.projectsRead === false) {
      nodes.push(h('div', { class: 'banner crit', role: 'alert', 'data-people-projects-error': 'true' },
        h('span', null, 'Could not load the project list. Project memberships are not shown. '),
        h('button', { type: 'button', 'data-action': 'retry-projects', onclick: retryProjects }, 'Try again')));
    }
    if (state.truncated) {
      nodes.push(h('div', { class: 'banner info', role: 'status', 'data-people-truncated': 'true' },
        `Showing people from the first ${MAX_PEOPLE_PROJECTS} of ${state.totalProjects} projects. Open a project’s People page to see members of a project not listed here.`));
    }
    if (state.pagedProjects.length) {
      nodes.push(h('div', { class: 'banner info', role: 'status', 'data-people-paged': 'true' },
        `More members exist than fit on one page for: ${state.pagedProjects.join(', ')}. Only the first page is shown here and on each project’s People page.`));
    }
    if (state.failedProjects.length) {
      nodes.push(h('div', { class: 'banner warn', role: 'status', 'data-people-failed': 'true' },
        `Could not load members for: ${state.failedProjects.join(', ')}. People from other projects are shown below.`));
    }
    if (!state.loaded && state.pendingProjectIds.size > 0 && (state.completedCount > 0 || state.accountsLoaded)) {
      const remaining = state.pendingProjectIds.size;
      nodes.push(h('div', { class: 'banner info', role: 'status', 'data-people-loading': 'true' },
        `Still reading ${remaining} more ${remaining === 1 ? 'project' : 'projects'}…`));
    }
    noticesHost.replaceChildren(...nodes);
  }

  function renderProjectsCell(person) {
    if (!person.projects.length) return h('span', { class: 'muted' }, '—');
    const nodes = [];
    person.projects.forEach((p, idx) => {
      if (idx > 0) nodes.push(', ');
      nodes.push(h('a', { href: ctx.href(`/p/${p.id}/people`), 'data-project-link': p.id }, `${p.name} (${p.role})`));
    });
    return nodes;
  }

  function renderActiveCell(person) {
    if (person.active === 'yes') return h('span', { class: 'chip ok' }, 'yes');
    if (person.active === 'no') return h('span', { class: 'chip crit' }, 'no');
    return h('span', { class: 'muted' }, '—');
  }

  function draw() {
    if (!isCurrent()) return;
    renderShowing();
    renderNotices();
    if (!su && ctx.projectsRead === false) {
      countHost.replaceChildren();
      tableHost.removeAttribute('aria-busy');
      tableHost.replaceChildren(
        h('div', { class: 'panel-body' },
          h('div', { class: 'state error', role: 'alert', 'data-state': 'error', 'data-people-projects-error': 'true' },
            h('div', { class: 'state-text' },
              h('strong', null, 'Could not load the project list'),
              h('p', null, 'The project list could not be read, so people in your projects cannot be loaded yet.')),
            h('div', { class: 'state-act' },
              h('button', { type: 'button', 'data-action': 'retry-projects', onclick: retryProjects }, 'Try again')))));
      return;
    }
    if (state.error) {
      countHost.replaceChildren();
      tableHost.removeAttribute('aria-busy');
      tableHost.replaceChildren(h('div', { class: 'panel-body' }, errorState(state.error, load)));
      return;
    }
    if (isUnlistedProject()) {
      countHost.replaceChildren();
      tableHost.removeAttribute('aria-busy');
      tableHost.replaceChildren(
        h('div', { class: 'panel-body', 'data-people-unavailable': 'true' },
          empty(
            'Project not available',
            `The project “${f.project}” is not in your project list, or you do not have access to it.`,
            h('button', { type: 'button', class: 'primary', 'data-action': 'show-all-unavailable', onclick: () => {
              setFilters({ project: ALL_PROJECTS, role: ANY, active: ANY, q: '' });
              syncFilterControls();
            } }, 'Show all projects'))));
      return;
    }
    if (ctx.projectsRead !== false && f.project !== ALL_PROJECTS && projectById(f.project) && !state.loadedProjectIds.has(f.project)) {
      countHost.replaceChildren();
      tableHost.removeAttribute('aria-busy');
      const name = projectName(f.project);
      tableHost.replaceChildren(
        h('div', { class: 'panel-body', 'data-people-unread': 'true' },
          empty(
            `${name} was not loaded here`,
            `This page loaded the first ${MAX_PEOPLE_PROJECTS} of ${state.totalProjects} projects, so ${name} was not read.`,
            h('a', { class: 'btn primary', href: ctx.href(`/p/${f.project}/people`), 'data-unread-project-link': f.project }, `Open ${name}’s People page`))));
      return;
    }
    const targetPending = f.project !== ALL_PROJECTS && state.pendingProjectIds.has(f.project);
    const hasPartialData = state.loaded || state.completedCount > 0 || (su && state.accountsLoaded);
    if (targetPending || !hasPartialData) {
      countHost.replaceChildren();
      tableHost.setAttribute('aria-busy', 'true');
      tableHost.replaceChildren(h('div', { class: 'panel-body' }, loading('Loading people…')));
      return;
    }
    const rows = filterPeople(state.people, f);
    countHost.replaceChildren(h('p', { class: 'small muted', 'data-people-count': '' }, countLine(rows, f, { projectName })));
    if (state.loaded) tableHost.removeAttribute('aria-busy');
    else tableHost.setAttribute('aria-busy', 'true');
    if (!rows.length) {
      tableHost.replaceChildren(h('div', { class: 'panel-body' }, empty('No matching people', 'Adjust the filters or choose show all projects.')));
      return;
    }
    const tableProps = state.loaded
      ? { class: 'stack-narrow', 'data-people-table': '' }
      : { class: 'stack-narrow', 'data-people-table-partial': '' };
    tableHost.replaceChildren(
      h('div', { class: 'table-wrap' },
        h('table', tableProps,
          h('thead', null,
            h('tr', null,
              h('th', { scope: 'col' }, 'Name'),
              h('th', { scope: 'col' }, 'Username'),
              h('th', { scope: 'col' }, 'Projects (role)'),
              h('th', { scope: 'col' }, 'Active'))),
          h('tbody', null, rows.map((p) =>
            h('tr', { 'data-person': p.id, 'data-active': p.active },
              h('td', { class: 'title' }, p.display_name),
              h('td', { class: 'secondary' }, p.username || '—'),
              h('td', { class: 'full-narrow' }, renderProjectsCell(p)),
              h('td', null, renderActiveCell(p))))))));
  }

  async function load() {
    if (!isCurrent()) return;
    abortCurrentLoad();
    const myLoad = ++loadSeq;
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    currentController = ctrl;
    pool.replaceController(ctrl);
    const isLoadCurrent = () => isCurrent() && loadSeq === myLoad;

    const { selected, truncated, totalProjects } = selectProjectsForPeople(projects);
    const loadedProjectIds = new Set(selected.map((p) => p.id));
    const pendingProjectIds = new Set(selected.map((p) => p.id));
    let accounts = [];
    const memberResults = new Array(selected.length);
    const pagedProjects = [];
    const failedProjects = [];
    let completedCount = 0;

    state = {
      loaded: !su && selected.length === 0,
      accountsLoaded: !su,
      completedCount: 0,
      pendingProjectIds,
      loadedProjectIds,
      error: null,
      people: [],
      truncated,
      totalProjects,
      pagedProjects,
      failedProjects,
    };

    if (!su && ctx.projectsRead === false) {
      state.loaded = true;
      draw();
      return;
    }

    const publish = () => {
      if (!isLoadCurrent()) return;
      const people = mergePeople({ accounts, memberResults: memberResults.filter(Boolean) });
      state = {
        loaded: state.accountsLoaded && pendingProjectIds.size === 0,
        accountsLoaded: state.accountsLoaded,
        completedCount,
        pendingProjectIds,
        loadedProjectIds,
        error: null,
        people,
        truncated,
        totalProjects,
        pagedProjects: pagedProjects.slice(),
        failedProjects: failedProjects.slice(),
      };
      draw();
    };

    if (su) {
      try {
        const answer = await ctx.api.accounts();
        if (!isLoadCurrent()) return;
        accounts = (answer && Array.isArray(answer.items)) ? answer.items : [];
        state.accountsLoaded = true;
        publish();
      } catch (error) {
        if (!isLoadCurrent()) return;
        state = {
          loaded: true,
          accountsLoaded: false,
          completedCount: 0,
          pendingProjectIds: new Set(),
          loadedProjectIds,
          error,
          people: [],
          truncated,
          totalProjects,
          pagedProjects: [],
          failedProjects: [],
        };
        draw();
        return;
      }
    } else if (selected.length === 0) {
      publish();
      return;
    }

    await Promise.all(selected.map((proj, index) => pool.schedule(() => !isLoadCurrent(), async (releaseSlot) => {
      if (!isLoadCurrent()) {
        releaseSlot();
        return;
      }
      try {
        const data = await readMembersWithDeadline(ctx, proj.id, timeoutMs, ctrl ? ctrl.signal : null, releaseSlot);
        if (!isLoadCurrent()) return;
        if (data && data.next_cursor) pagedProjects.push(proj.name || proj.id);
        memberResults[index] = { project: proj, items: (data && Array.isArray(data.items)) ? data.items : [], failed: false };
      } catch (err) {
        if (!isLoadCurrent() || (err && err.superseded)) return;
        failedProjects.push(proj.name || proj.id);
        memberResults[index] = { project: proj, items: [], failed: true };
      }
      pendingProjectIds.delete(proj.id);
      completedCount += 1;
      publish();
    })));
    if (currentController === ctrl) {
      currentController = null;
      pool.clearController(ctrl);
    }
  }

  // Superuser-only "New person" panel (moved from People & access, §3.1 / GO condition 4).
  // Optional "Add to project P as ROLE" appears only when the superuser has at least one eligible unarchived project,
  // and calls setProjectMember (one-route rule (a)).
  let newPersonPanel = null;
  if (su) {
    const grantable = projects.filter((p) => isOwner(p) && !p.archived && p.usable !== false);
    const projectChoice = grantable.length
      ? h('div', { class: 'form-row' },
          field({ id: 'u-project', label: 'Add to project (optional)', type: 'select', value: '',
            options: [['', 'None — account only'], ...grantable.map((p) => [p.id, p.name || p.id])] }),
          field({ id: 'u-role', label: 'Role', type: 'select', value: 'contributor', options: ROLE_NAMES }))
      : null;
    const form = h('form', { class: 'form', novalidate: true },
      h('div', { class: 'form-row' },
        field({ id: 'u-username', label: 'Username', hint: 'Lowercase letters, digits, dot, dash or underscore.', required: true }),
        field({ id: 'u-name', label: 'Display name', hint: 'How colleagues will see them.' })),
      projectChoice,
      h('p', { class: 'small muted' }, 'New accounts have no password. After creating one, issue a reset code on ', h('a', { href: ctx.href('/admin/users') }, 'People & access'), ' so they can set their own.'),
      h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Create account')));

    const projSel = form.querySelector('#u-project');
    const roleSel = form.querySelector('#u-role');
    if (projSel && roleSel) {
      const syncRoleDisabled = () => { roleSel.disabled = !projSel.value; };
      syncRoleDisabled();
      projSel.addEventListener('change', syncRoleDisabled);
    }

    const createOutcomeHost = h('div', { 'data-new-person-outcome': '' });

    function renderMembershipRefusal({ createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName, reason }) {
      createOutcomeHost.replaceChildren(
        h('div', { class: 'banner crit', role: 'alert', 'data-membership-outcome': 'refused' },
          h('p', null,
            `Account created for ${createdLabel} (${createdUsername}), but adding them to ${chosenProjectName} as ${chosenRole} failed: ${reason}`),
          h('div', { class: 'actions' },
            h('a', { class: 'btn', href: ctx.href(`/p/${chosenProject}/people`) }, `Open ${chosenProjectName}’s People page`),
            h('button', { type: 'button', class: 'ghost', onclick: () => createOutcomeHost.replaceChildren() }, 'Dismiss'))));
    }

    function renderMembershipUncertain({ created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName, note = null }) {
      const noteEl = note ? h('p', { class: 'small' }, note) : null;
      const retryBtn = h('button', { type: 'button', class: 'primary', 'data-action': 'retry-membership' }, `Retry adding to ${chosenProjectName}`);
      const checkBtn = h('button', { type: 'button', 'data-action': 'check-membership' }, 'Check membership');
      retryBtn.addEventListener('click', async () => {
        if (!isCurrent()) return;
        const outcome = await attemptMembership({ created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName, button: retryBtn });
        if (!isCurrent()) return;
        if (outcome && outcome.ok) load();
      });
      checkBtn.addEventListener('click', async () => {
        if (!isCurrent()) return;
        checkBtn.disabled = true;
        try {
          const data = await ctx.api.members(chosenProject);
          if (!isCurrent()) return;
          const items = (data && Array.isArray(data.items)) ? data.items : [];
          const found = items.find((m) => m && m.user_id === created.id);
          if (found) {
            createOutcomeHost.replaceChildren(
              h('div', { class: 'banner info', role: 'status', 'data-membership-outcome': 'confirmed' },
                `Confirmed: ${createdLabel} (${createdUsername}) is a member of ${chosenProjectName} (${found.role}).`));
            load();
            return;
          }
          const detail = data && data.next_cursor
            ? `${createdLabel} was not on the first page of ${chosenProjectName}. Open the project’s People page or retry adding them.`
            : `${createdLabel} is not yet listed in ${chosenProjectName}. You can retry adding them without re-creating the account.`;
          renderMembershipUncertain({ created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName, note: detail });
        } catch {
          if (!isCurrent()) return;
          renderMembershipUncertain({
            created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName,
            note: `Could not read ${chosenProjectName} right now. Try checking again or retry adding them.`,
          });
        } finally {
          checkBtn.disabled = false;
        }
      });
      createOutcomeHost.replaceChildren(
        h('div', { class: 'banner crit', role: 'alert', 'data-membership-outcome': 'uncertain' },
          h('p', null,
            `Account created for ${createdLabel} (${createdUsername}), but the server could not confirm whether adding them to ${chosenProjectName} as ${chosenRole} succeeded. Do not create the account again; check or retry this membership below.`),
          noteEl,
          h('div', { class: 'actions' },
            retryBtn,
            checkBtn,
            h('a', { class: 'btn', href: ctx.href(`/p/${chosenProject}/people`) }, `Open ${chosenProjectName}’s People page`),
            h('button', { type: 'button', class: 'ghost', onclick: () => createOutcomeHost.replaceChildren() }, 'Dismiss'))));
    }

    async function attemptMembership({ created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName, button }) {
      if (button) button.disabled = true;
      try {
        await (() => setProjectMember(ctx, chosenProject, created.id, chosenRole))();
        if (!isCurrent()) return { ok: false, stale: true };
        createOutcomeHost.replaceChildren();
        toast(`${createdLabel} added to ${chosenProjectName} as ${chosenRole}`);
        return { ok: true };
      } catch (error) {
        if (!isCurrent()) return { ok: false, stale: true };
        const uncertain = Boolean(error && (error.uncertain || error.status === 0 || error.status >= 500 || error.name === 'TimeoutError'));
        if (uncertain) {
          renderMembershipUncertain({ created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName });
        } else {
          renderMembershipRefusal({
            createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName,
            reason: describe(error),
          });
        }
        return { ok: false, uncertain };
      } finally {
        if (button) button.disabled = false;
      }
    }

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!isCurrent()) return;
      const v = formValues(form);
      const username = (v['u-username'] || '').trim().toLowerCase();
      if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(username)) {
        return setFieldError(form, 'u-username', 'Use 2–64 characters: letters, digits, dot, dash or underscore.');
      }
      setFieldError(form, 'u-username', '');
      const displayName = (v['u-name'] || '').trim() || username;
      // F01: capture project and role at submission time before awaiting account creation.
      const chosenProject = projSel ? projSel.value : '';
      const chosenRole = roleSel ? (roleSel.value || 'contributor') : 'contributor';
      const chosenProjectName = chosenProject ? projectName(chosenProject) : '';
      createOutcomeHost.replaceChildren();
      const submitBtn = form.querySelector('button[type=submit]') || form.querySelector('button');
      const created = await act(submitBtn, () => ctx.api.createAccount(username, displayName), {
        onError: (e) => {
          if (!isCurrent()) return true;
          if (e.status === 409 || e.status === 422) { setFieldError(form, 'u-username', e.message); return true; }
          return false;
        },
      }).catch(() => null);
      if (!created || !isCurrent()) return;
      toast('Account created');
      if (typeof form.reset === 'function') form.reset();
      if (projSel && roleSel) { projSel.value = ''; roleSel.disabled = true; }
      const createdLabel = created.display_name || displayName || username;
      const createdUsername = created.username || username;
      if (chosenProject && created.id) {
        await attemptMembership({ created, createdLabel, createdUsername, chosenProject, chosenRole, chosenProjectName, button: submitBtn });
        if (!isCurrent()) return;
      }
      load();
    });

    newPersonPanel = h('section', { class: 'panel', 'data-panel': 'new-person' },
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'New person')),
      h('div', { class: 'panel-body' }, form, createOutcomeHost));
  }

  buildFilters();
  renderShowing();
  load();

  const head = pageHead({
    title: 'People',
    lede: su
      ? 'Everyone on this installation. Roles are managed in each project’s People section.'
      : 'People in the projects you can read. Roles are managed in each project’s People section.',
    actions: su ? h('button', { type: 'button', class: 'primary', 'data-action': 'new-person', onclick: () => {
      const input = newPersonPanel && newPersonPanel.querySelector('#u-username');
      if (!input) return;
      if (typeof input.scrollIntoView === 'function') input.scrollIntoView({ block: 'center' });
      if (typeof input.focus === 'function') input.focus({ preventScroll: true });
    } }, 'New person') : null,
  });

  return h('div', { class: 'stack' },
    head,
    showingHost,
    noticesHost,
    filtersHost,
    countHost,
    tableHost,
    newPersonPanel);
}
