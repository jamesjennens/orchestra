// The Program page, the program manager's dashboard (kittrial-5bb.453; PROGRAM_DESIGN.md sections 5 and 9.4). It
// shows the server's program view as text: the coverage block first, then the areas, the interfaces, the program
// requirements' coverage, and the decisions and suggestions. Every name, number and sentence is the server's; an
// area the reader may not read is one line, "not visible to you", with no number. The page itself always reads
// the view, so a stale menu flag only shows or hides the link.
import { h } from '../dom.js';
import { pageHead, errorState, empty, roleTag } from '../ui.js';

// Whether the project menu shows "Program": the server's cached flag on the project (Q1 at VERIFIED).
export function showsProgram(project) {
  return Boolean(project && project.program === true);
}

// The program projects the rail's "Programs" entry and the /programs page list (kittrial-5bb.522 slice 5): the same
// flag, less an archived project (as the switcher) and an unusable one (as the Projects page, which never links it).
export function programsOf(projects) {
  return (projects || []).filter((p) => showsProgram(p) && !p.archived && p.usable !== false);
}

// /programs, for a person who can read several programs. Its one read is the project list, read again as the Projects
// page does; the program page each card opens checks for itself.
export async function list(ctx) {
  const view = ctx.currentView();
  await ctx.refreshProjects();
  const head = pageHead({ title: 'Programs', lede: 'Program projects you can read. A program shows only the areas you may read.' });
  // A list that could not be read says nothing about access, so it is never shown as "none".
  if (ctx.projectsRead === false) {
    return h('div', { class: 'stack' }, head, h('div', { class: 'panel' }, h('div', { class: 'panel-body stack', role: 'alert' },
      h('p', null, 'The project list could not be read just now.'),
      // Only while this page is still the one shown. The list first, so that the rail render() draws shows the entry again too.
      h('div', null, h('button', { type: 'button', onclick: async () => { await ctx.refreshProjects(); if (ctx.currentView() === view) await ctx.render(); } }, 'Try again')))));
  }
  const programs = programsOf(ctx.projects);
  return h('div', { class: 'stack' }, head, programs.length
    ? h('div', { class: 'cards' }, programs.map((p) => h('a', { class: 'card', href: ctx.href('/p/' + p.id + '/program') },
      h('div', { class: 'toolbar' }, h('h2', { class: 'small' }, p.name), roleTag(p.role)))))
    : empty('You can read no program project.'));
}

function coordinatorsText(found) {
  if (!found) return '';
  const people = (found.people || []).map((p) => `${p.display_name} (${p.role})`);
  const agents = (found.agents || []).map((a) => `${a.name} (agent of ${a.owner_display_name})`);
  return people.concat(agents).join(', ') || 'none';
}

export function areaRow(row) {
  if (!row.visible) {
    return h('tr', { 'data-area': row.area },
      h('td', null, row.area), h('td', null, row.state), h('td', { colspan: '5', class: 'muted' }, row.note));
  }
  const lanes = row.lanes || {};
  return h('tr', { 'data-area': row.area },
    h('td', null, row.area), h('td', null, row.state), h('td', null, String(row.open_tasks)),
    h('td', null, String(lanes.waiting_too_long)), h('td', null, String(lanes.expect_by_passed)),
    h('td', null, String(lanes.your_move_idle ?? 0)),
    h('td', null, coordinatorsText(row.coordinators)));
}

// kittrial-5bb.507: the lane rows behind an area's counts, in a collapsed details under its row, as the server
// wrote them (the holder's display name, the task, its state, who it waits on, expect-by, flags). The link goes
// to the area's own Lanes page. A row the reader may not see has no details element at all.
export function laneRowsRow(row) {
  if (!row.visible) return null;
  const lanes = row.lanes_rows || [];
  const held = [];
  for (const lane of lanes) {
    const holder = lane.display_name || lane.lane || '';
    const flags = (entry) => (entry.flags || []).join(', ');
    if (!(lane.held || []).length) {
      held.push(h('tr', { 'data-lane': holder }, h('td', null, holder), h('td', { colspan: '5', class: 'muted' },
        lane.idle ? 'idle' : 'holds nothing')));
    }
    for (const entry of lane.held || []) {
      held.push(h('tr', { 'data-lane': holder, 'data-task': entry.task },
        h('td', null, holder), h('td', null, `${entry.task} ${entry.title || ''}`.trim()),
        h('td', null, entry.state || ''), h('td', null, entry.job ? `own job: ${String(entry.job).slice(0, 120)}` : (entry.waiting_on_name || entry.waiting_on || '')),
        h('td', null, entry.expect_by || ''), h('td', null, flags(entry))));
    }
  }
  const summary = `Lanes (${row.lanes_total ?? lanes.length})`;
  return h('tr', { 'data-area-lanes': row.area },
    h('td', { colspan: '7' },
      h('details', null, h('summary', null, summary),
        lanes.length ? h('table', { class: 'table', 'data-table': 'area-lanes' },
          h('thead', null, h('tr', null, ...['Holder', 'Task', 'State', 'Waiting on', 'Expect by', 'Flags']
            .map((label) => h('th', null, label)))),
          h('tbody', null, ...held)) : h('p', { class: 'muted' }, 'No lane to show.'),
        row.lanes_more ? h('p', { class: 'small muted' }, row.lanes_more) : null,
        h('a', { href: '#/p/' + encodeURIComponent(row.area) + '/lanes' }, 'Open the area\'s Lanes page'))));
}

export function areasTable(areas) {
  const items = (areas && areas.items) || [];
  if (!items.length) return h('p', { class: 'muted', 'data-empty': 'areas' }, 'This project lists no areas.');
  return h('table', { class: 'table', 'data-table': 'areas' },
    h('thead', null, h('tr', null, ...['Area', 'Link', 'Open tasks', 'Lanes waiting long', 'Lanes past expect-by',
      'Lanes with an idle move', 'Coordinators'].map((label) => h('th', null, label)))),
    h('tbody', null, ...items.flatMap((row) => [areaRow(row), laneRowsRow(row)])));
}

export function requirementsTable(requirements) {
  const items = (requirements && requirements.items) || [];
  const rows = items.map((row) => h('tr', { 'data-requirement': row.key },
    h('td', null, row.key),
    h('td', null, row.flags && row.flags.includes('cites-superseded-revision')
      ? `${row.area}: ${row.design}#${row.heading} cites ${row.token}` : (row.title || '')),
    h('td', null, (row.flags || []).join(', '))));
  return h('div', { class: 'stack' },
    h('p', { class: 'small muted' }, (requirements && requirements.scope) || ''),
    items.length ? h('table', { class: 'table', 'data-table': 'requirements' },
      h('thead', null, h('tr', null, ...['Requirement', 'Detail', 'Flag'].map((label) => h('th', null, label)))),
      h('tbody', null, ...rows))
      : h('p', { class: 'muted', 'data-empty': 'requirements' }, 'Nothing to show for the areas read.'));
}

// kittrial-5bb.454: the program's binding decisions, each with its bound areas' adoption states, as text.
export function decisionsTable(decisions) {
  const items = (decisions && decisions.items) || [];
  const rows = items.map((d) => {
    const areas = Object.entries(d.areas || {}).map(([area, entry]) =>
      `${area}: ${entry.state}${entry.reason ? ` (${entry.reason})` : ''}`).join('; ');
    const flags = (d.flags || []).concat(d.superseded ? ['superseded'] : []);
    return h('tr', { 'data-decision': d.id }, h('td', null, d.id), h('td', null, d.title || ''),
      h('td', null, d.owner_only ? 'owner-only' : ''), h('td', null, [flags.join(', '), areas].filter(Boolean).join('; ')));
  });
  return h('div', { class: 'stack' },
    h('p', { class: 'small muted' }, (decisions && decisions.scope) || ''),
    items.length ? h('table', { class: 'table', 'data-table': 'decisions' },
      h('thead', null, h('tr', null, ...['Decision', 'Title', 'Kind', 'Areas'].map((label) => h('th', null, label)))),
      h('tbody', null, ...rows))
      : h('p', { class: 'muted', 'data-empty': 'decisions' }, 'No program decision binds an area.'));
}

// The open suggestions from areas, oldest first, with the From: line each cites, as written.
export function suggestionsTable(suggestions) {
  const items = (suggestions && suggestions.items) || [];
  if (!items.length) return h('p', { class: 'muted', 'data-empty': 'suggestions' }, 'No open suggestion.');
  return h('table', { class: 'table', 'data-table': 'suggestions' },
    h('thead', null, h('tr', null, ...['Suggestion', 'Title', 'From', 'Raised'].map((label) => h('th', null, label)))),
    h('tbody', null, ...items.map((s) => h('tr', { 'data-suggestion': s.id }, h('td', null, s.id),
      h('td', null, s.title || ''), h('td', null, s.from || ''), h('td', null, s.created_at || '')))));
}

// kittrial-5bb.467: the register, as text. Providers and consumers are the readable areas only (the server's scope
// sentence says so); every cell is a text node, so a name or meaning with markup or bidi controls shows as written.
const roles = (list) => (list || []).map((u) => `${u.area}@${u.minimum}`).join(', ');

function attributionText(text, verified) {
  if (!text) return '';
  return verified === true ? text : `${text} [unverified]`;
}

function interfaceState(row) {
  const parts = [`${row.lifecycle || ''} r${row.revision}`];
  if (row.attribution) {
    parts.push(`(${attributionText(row.attribution, row.attribution_verified)})`);
  }
  const origin = row.proposal_origin;
  if (origin && origin.route === 'ssh-jjbp-staging') {
    parts.push(`(SSH via JJBP staging, ${origin.principal})`);
  }
  const pending = row.pending_draft;
  if (pending && pending.revision !== undefined && pending.revision !== null
      && (pending.revision !== row.revision || row.lifecycle !== 'draft')) {
    const attr = attributionText(pending.attribution, pending.attribution_verified);
    parts.push(`(pending draft r${pending.revision}${attr ? `: ${attr}` : ''})`);
  }
  return parts.join(' ');
}

export function interfacesTable(interfaces) {
  const part = interfaces || {};
  if (part.state !== 'ok') {
    return h('p', { class: 'muted', 'data-state': part.state || '' }, part.note || '');
  }
  const items = part.items || [];
  const rows = items.map((row) => h('tr', { 'data-interface': row.key },
    h('td', null, row.key), h('td', null, row.name || ''), h('td', null, interfaceState(row)),
    h('td', null, roles(row.providers)), h('td', null, roles(row.consumers)),
    h('td', null, (row.flags || []).join(', '))));
  return h('div', { class: 'stack' },
    h('p', { class: 'small muted', 'data-scope': 'interfaces' }, part.scope || ''),
    items.length ? h('table', { class: 'table', 'data-table': 'interfaces' },
      h('thead', null, h('tr', null, ...['Interface', 'Name', 'State', 'Provided by', 'Consumed by', 'Flags']
        .map((label) => h('th', null, label)))),
      h('tbody', null, ...rows))
      : h('p', { class: 'muted', 'data-empty': 'interfaces' }, 'The register holds no interface.'));
}

function section(name, title, body) {
  return h('section', { class: 'panel', 'data-panel': name },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, title)),
    h('div', { class: 'panel-body' }, body));
}

export function view(read) {
  return [
    h('p', { class: 'coverage', 'data-coverage': '' }, (read.coverage && read.coverage.text) || ''),
    section('areas', 'Areas', areasTable(read.areas)),
    section('interfaces', 'Interfaces', interfacesTable(read.interfaces)),
    section('requirements', 'Program requirements', requirementsTable(read.requirements)),
    section('decisions', 'Decisions', decisionsTable(read.decisions)),
    section('suggestions', 'Suggestions', suggestionsTable(read.suggestions)),
  ];
}

export async function page(ctx, { pid }) {
  const host = h('div', { class: 'stack' });
  const head = () => pageHead({
    crumbs: [{ label: 'Projects', href: ctx.href('/projects') }, { label: pid, href: ctx.href('/p/' + pid) }, { label: 'Program' }],
    title: 'Program', lede: 'The areas linked with this program, read under your own permissions. A link grants nothing.' });
  async function draw(cursor, interfacesOffset) {
    let read;
    try { read = await ctx.api.programView(pid, cursor, interfacesOffset); } catch (error) {
      host.replaceChildren(head(), errorState(error, () => draw(cursor, interfacesOffset)));
      return;
    }
    const next = read.areas && read.areas.next_cursor;
    const moreInterfaces = read.interfaces && read.interfaces.next_offset;
    host.replaceChildren(head(), ...view(read),
      next || moreInterfaces ? h('div', { class: 'toolbar' },
        next ? h('button', { type: 'button', onclick: () => draw(next, interfacesOffset) }, 'Next areas') : null,
        // An areas cursor is bound to the whole query, interfaces_offset included (kittrial-5bb.467 r3): the next
        // interfaces page starts the areas from their first page instead of sending a cursor the server refuses.
        moreInterfaces ? h('button', { type: 'button', onclick: () => draw(null, moreInterfaces) }, 'Next interfaces') : null) : null);
  }
  await draw(null);
  return host;
}
