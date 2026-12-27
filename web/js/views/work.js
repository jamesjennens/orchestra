import { h, time, copyButton, confirmDialog } from '../dom.js';
import { pageHead, setPageKey, reviewChip, statusChip, priority, empty, field, setFieldError, formValues, act, roleTag, waitsOnReader } from '../ui.js';
import { agentCard, attentionOf } from './agents.js';
import { myContributionsPanel } from './proposals.js';
import { waitingOnYouPanel } from './waiting.js';
import { encodeProjectFilter, decodeProjectFilter } from './people.js';
import { notices as interviewNotices } from './interviews.js';

function workTable(ctx, rows, { showProject = true, emptyTitle, emptyBody }) {
  if (!rows.length) return empty(emptyTitle, emptyBody);
  return h('div', { class: 'table-wrap' }, h('table', { class: 'task-list-work' },
    h('thead', null, h('tr', null,
      h('th', { scope: 'col', class: 'task-title-column' }, 'Task'),
      showProject ? h('th', { scope: 'col', class: 'hide-narrow task-project-column' }, 'Project') : null,
      h('th', { scope: 'col', class: 'task-state-column' }, 'State'),
      h('th', { scope: 'col', class: 'task-next-column' }, 'Next action'),
      h('th', { scope: 'col', class: 'hide-narrow num task-updated-column' }, 'Updated'))),
    h('tbody', null, rows.map((t) => {
      const href = ctx.href(`/p/${t.project_id}/t/${t.id}`);
      return h('tr', { class: 'row-link', onclick: (e) => { if (e.target.tagName !== 'A') ctx.go(`/p/${t.project_id}/t/${t.id}`); } },
        h('td', { class: 'task-title-cell' },
          // A requirement record is not claimable work: marked plainly wherever a row is
          // shown, with the way to the page it is edited on (kittrial-5bb.277).
          t.requirement_record ? h('span', { class: 'chip', title: 'A requirement record, not claimable work' }, 'Requirement') : null,
          h('a', { class: 'title task-list-title', href, title: t.title || t.id }, t.title || t.id), h('div', { class: 'sub' }, t.priority != null ? [priority(t.priority), ' · '] : null, h('span', { class: 'mono' }, t.id),
            t.requirement_record ? [' · ', h('a', { href: ctx.href(`/p/${t.project_id}/requirements`) }, 'Edit on Requirements')] : null)),
        showProject ? h('td', { class: 'hide-narrow task-project-column' }, t.project_name || '') : null,
        h('td', { class: 'task-state-column' }, t.review_state && t.review_state !== 'none' ? reviewChip(t.review_state) : statusChip(t.status)),
        h('td', { class: 'task-next-column' }, t.next_action ? t.next_action.text : h('span', { class: 'muted' }, '—'),
          t.blocked ? [' ', h('span', { class: 'chip crit', title: 'The latest checkpoint lists unresolved items' }, 'Blocked')] : null,
          // kittrial-5bb.237 (G6): an unreadable blocking count is not "not blocked".
          t.blocking_unknown ? [' ', h('span', { class: 'chip warn', title: 'The blocking count could not be read, so whether this is blocked is unknown' }, 'Blocked?')] : null,
          t.recommended ? [' ', h('span', { class: 'chip ok', title: 'A reviewer recommends approving this revision. An owner still decides.' }, 'Recommended')] : null,
          t.pending_request_ids && t.pending_request_ids.length ? h('div', { class: 'sub' }, 'Open requests: ', t.pending_request_ids.join(', ')) : null),
        // Canonical queue rows carry no update time; the review wait start is shown instead.
        h('td', { class: 'hide-narrow muted num task-updated-column' }, t.updated_at ? time(t.updated_at) : t.waiting_since ? time(t.waiting_since) : ''));
    }))));
}

// What waits on the reader is ui.js's waitsOnReader (kittrial-5bb.525 slice b r2; shared with Tasks since (c) r2).

// Who may take an owner step on a row (kittrial-5bb.525 r3, FIXP: the party rule). A review or integration
// step counts only when the server listed THAT row in this reader's to_review: the server applies the party
// rule there (an author or assignee of the reader's own party is left out), and a project role does not.
// Other owner steps (closing an integrated task, accepting a requirement) are not in to_review; for them an
// owner or coordinator of the project, as the project list says, is the one who acts.
const REVIEW_STEPS = new Set(['awaiting-review', 'legacy-review-ready', 'approved', 'awaiting-integration']);
function approverIn(ctx, data) {
  const listed = new Set(data.to_review.map((t) => t.project_id + '/' + t.id));
  const role = (pid) => ['owner', 'coordinator', 'superuser'].includes(((ctx.projects || []).find((p) => p.id === pid) || {}).role);
  return (t) => (REVIEW_STEPS.has(t.review_state) ? listed.has(t.project_id + '/' + t.id) : role(t.project_id));
}

// The header's key: the distinct tasks (project and id) that wait on the reader, across the lists
// this page shows. When the read is incomplete (a project unreadable, or more work than one read
// covers) the count is not the whole, so the page shows no number (the banner says why).
function workKey(ctx, data, incomplete, revisions, assigned) {
  if (incomplete) return null;
  const ids = revisions.concat(data.to_review, assigned)
    .reduce((set, t) => (waitsOnReader(ctx, t, approverIn(ctx, data)) ? set.add(t.project_id + '/' + t.id) : set), new Set());
  const waiting = data.waiting_on_you;
  if (waiting && typeof waiting === 'object') {
    for (const w of (waiting.items || []).concat(waiting.silent || [])) {
      if (w && (w.project || w.project_id) && (w.task || w.id)) {
        ids.add((w.project || w.project_id) + '/' + (w.task || w.id));
      }
    }
  }
  const n = ids.size;
  return { num: n, label: n === 1 ? 'waits on you' : 'wait on you', source: 'my-work:distinct-next-step-is-yours' };
}

// The next action: the oldest review or other owner step that waits on you, then the oldest
// revision request, then the oldest of your own tasks to deliver. None when nothing waits.
function workNext(ctx, data, revisions, assigned) {
  const yours = (rows) => rows.filter((t) => waitsOnReader(ctx, t, approverIn(ctx, data)));
  const since = (t) => Date.parse(t.waiting_since || t.updated_at || '') || Infinity;
  const oldest = (rows) => rows.slice().sort((a, b) => since(a) - since(b))[0];
  const reviews = yours(data.to_review), revise = yours(revisions), deliver = yours(assigned);
  const [rows, label] = reviews.length ? [reviews, 'Open the oldest review']
    : revise.length ? [revise, 'Open the oldest revision request']
      : deliver.length ? [deliver, 'Open your oldest task'] : [[], null];
  if (!label) return null;
  const t = oldest(rows);
  return h('a', { class: 'btn primary', href: ctx.href(`/p/${t.project_id}/t/${t.id}`), 'data-next-action': t.id }, label);
}

// My work's optional project filter (kittrial-5bb.522 slice 5, PROJECT_CROSS_SECTION_DESIGN.md §8 Q3). A view filter
// over the answer already read, never a permission: it is off by default, sends nothing, and narrows the three task
// tables only, so attention stays whole.
//
// The projects GET /v1/me/work reads: the caller's own memberships, not archived, the first 50 in the list's order
// (http_service.py ME_WORK_MAX_PROJECTS; tests/test_my_work_filter_522s5.py keeps the two equal), less the ones the
// answer says it could not read. A project outside them has no rows here for a reason that is not "nothing waits".
const ME_WORK_MAX_PROJECTS = 50;
function askedProjects(ctx) {
  const mine = ctx.projects.filter((p) => !p.archived && (p.members || []).includes(ctx.me && ctx.me.id));
  return mine.slice(0, ME_WORK_MAX_PROJECTS);
}
function readProjects(ctx, data) {
  const failed = new Set((data.unavailable || []).map((u) => u && u.project));
  const read = askedProjects(ctx).filter((p) => !failed.has(p.id));
  // The project list can be older than this answer (a project joined since): rows prove their project was read.
  for (const t of data.assigned.concat(data.to_review)) {
    if (t.project_id && !read.some((p) => p.id === t.project_id)) read.push({ id: t.project_id, name: t.project_name });
  }
  // So do waits: the server lists them only for a project whose tasks it read (http_service.py me_work).
  const woy = data.waiting_on_you && typeof data.waiting_on_you === 'object' ? data.waiting_on_you : {};
  for (const w of (woy.items || []).concat(woy.silent || [])) {
    if (w && w.project && !read.some((p) => p.id === w.project)) read.push({ id: w.project, name: w.project_name });
  }
  return read;
}
// Why My work holds nothing of project `pid`, which it did not read. One true reason per case.
function unreadReason(ctx, pid) {
  const found = ctx.projects.find((p) => p.id === pid);
  if (!found) return `${pid} is not one of your projects.`;
  const name = found.name || pid;
  const why = !(found.members || []).includes(ctx.me && ctx.me.id) ? `My work reads only projects you are a member of, so it has no tasks for ${name} here.`
    : found.archived ? 'My work does not read archived projects.'
      : !askedProjects(ctx).includes(found) ? `My work read your first ${ME_WORK_MAX_PROJECTS} projects; ${name} is not among them.`
        : `${name} could not be read just now.`;
  if (found.usable === false) return why;   // its pages do not open, so no link (as in the directory below)
  return [why, ' ', h('a', { href: ctx.href('/p/' + pid) }, `Open ${name}'s Tasks page.`)];
}

const WORK_FILTER_ID = 'work-project-filter';
// The control under the page head. `filter` is null or { pid, name, read }; `open` shows the select with no filter
// set; `last` is the remembered project; `set(pid, used)` filters (null: all projects), `toggle()` opens or shuts
// the select.
function filterControl({ filter, readable, open, last, set, toggle }) {
  const offered = filter ? (filter.read ? filter : null) : readable.find((p) => p.id === last);
  const pid = filter && filter.pid;
  const select = h('select', { id: WORK_FILTER_ID, 'aria-label': 'Filter by project', 'data-work-filter': 'project', hidden: !filter && !open,
    onchange: (event) => set(decodeProjectFilter(event.target.value), 'select') },
    h('option', { value: encodeProjectFilter(null), selected: !filter }, 'All projects'),
    filter && !filter.read ? h('option', { value: encodeProjectFilter(pid), selected: true }, `${filter.name} (not read by My work)`) : null,
    readable.map((p) => h('option', { value: encodeProjectFilter(p.id), selected: p.id === pid }, p.name || p.id)));
  return h('div', { class: 'stack', 'data-work-filter': '' },
    h('div', { class: 'filters' },
      offered ? h('button', { type: 'button', 'data-action': 'only-project', 'aria-pressed': String(Boolean(filter)),
        onclick: () => set(filter ? null : offered.id, 'chip') }, `Only ${offered.name || offered.id}`) : null,
      filter ? null : h('button', { type: 'button', class: 'link', 'data-action': 'choose-project', 'aria-expanded': String(open), 'aria-controls': WORK_FILTER_ID,
        onclick: toggle }, offered ? 'Other project…' : 'Filter by project…'),
      select),
    filter ? h('p', { class: 'small', 'data-showing': '' }, `Showing: tasks in ${filter.name}${filter.read ? '' : ' (not read by My work)'} · other panels: all projects · `,
      h('button', { type: 'button', class: 'link', 'data-action': 'change-filters', onclick: () => select.focus() }, 'change'), ' · ',
      h('button', { type: 'button', class: 'link', 'data-action': 'show-all', onclick: () => set(null, 'chip') }, 'show all projects')) : null);
}

export async function home(ctx) {
  if (!ctx.projects.length) return welcome(ctx);
  // Taken before the reads: the filter in the address, and this render, so a late click writes on no later page.
  const view = typeof ctx.currentView === 'function' ? ctx.currentView() : undefined;
  // A blank value names no project: no filter.
  const asked = (decodeProjectFilter(((ctx.query && ctx.query.get('project')) || '').trim()) || '').trim() || null;
  // Read once: ctx.rememberedProject() forgets a project this page's list lacks, and another tab may have joined and
  // remembered one since, so a redraw must not ask again.
  const last = typeof ctx.rememberedProject === 'function' ? ctx.rememberedProject() : null;
  const [data, contributions] = await Promise.all([ctx.api.myWork(), myContributionsPanel(ctx)]);
  const woy = data.waiting_on_you;
  const waitingIncomplete = Boolean(
    woy && typeof woy === 'object' && (
      (Array.isArray(woy.unavailable) && woy.unavailable.length > 0)
      || woy.partial
      || woy.truncated
      || Number(woy.unreadable_count || 0) > 0
      || woy.snooze_journal_incomplete
      || woy.snooze_journal_damaged_count
      || (Array.isArray(woy.snooze_journal_warnings) && woy.snooze_journal_warnings.length > 0)
    )
  );
  const incomplete = Boolean(data.truncated || (data.unavailable && data.unavailable.length) || waitingIncomplete);
  const revisions = data.assigned.filter((t) => t.review_state === 'changes-requested');
  const assigned = data.assigned.filter((t) => t.review_state !== 'changes-requested');
  const panel = (title, count, body, note) => h('section', { class: 'panel', 'aria-labelledby': 'h-' + title.replace(/\W+/g, '') },
    h('div', { class: 'panel-head' }, h('h2', { id: 'h-' + title.replace(/\W+/g, ''), class: 'small' }, title, ' ', h('span', { class: 'nav-count' }, count)), note ? h('span', { class: 'small muted' }, note) : null),
    body);
  const myAgents = data.agents || [];
  // Slice 5 (kittrial-5bb.427, design 2.5): My work shows one row per agent that
  // needs its owner; the full card grid stays on My agents. The row keeps
  // DIV[data-agent] with the name as its first H3 (pinned); only the lead
  // line is added.
  // kittrial-5bb.237 r2 (F1): an agent whose work read FAILED (error) or was
  // INCOMPLETE (unknown) is the one the owner most needs to see, so it must not be
  // dropped by this panel. not-computed maps to unknown in agents.js.
  const needed = myAgents.filter((a) => ['feedback', 'error', 'unknown', 'idle'].includes(attentionOf(a)));
  const agentsPanel = needed.length ? h('section', { class: 'panel', 'aria-labelledby': 'h-agents' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small', id: 'h-agents' }, 'Your agents ', h('span', { class: 'nav-count' }, `${needed.length} need you`)),
      h('span', { class: 'small muted' }, 'As of ', new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }), ' · ', h('button', { type: 'button', class: 'link', onclick: () => ctx.render() }, 'Refresh'))),
    h('div', { class: 'panel-body agent-grid' }, needed.map((a) => h('div', { class: 'stack', 'data-agent': a.id || a.agent_id || a.name },
      agentCard(ctx, a, { compact: false }))))) : null;
  const readable = readProjects(ctx, data);
  const filterOn = (pid) => {
    if (!pid) return null;
    const found = readable.find((p) => p.id === pid);
    return { pid, read: Boolean(found), name: (found || ctx.projects.find((p) => p.id === pid) || {}).name || pid };
  };
  let filter = filterOn(asked);
  let open = false;

  // What a filter changes, each drawn from the answer already read. With none, the words are today's.
  const lede = () => `Everything waiting on you across ${ctx.projects.filter((p) => !p.archived).length} active project(s). `
    + (!filter ? 'Opening a task never marks it done.'
      : filter.read ? `The task lists below show ${filter.name} only.` : `The task lists below are for ${filter.name}, which My work did not read.`);
  const key = () => {
    const whole = workKey(ctx, data, incomplete, revisions, assigned);
    return whole && filter ? { ...whole, label: whole.label + ', all projects' } : whole;
  };
  const next = () => {
    const link = workNext(ctx, data, revisions, assigned);
    if (link && filter) link.append(' (all projects)');
    return link;
  };
  // Slice 5 (design 2.5, 2.7): empty groups are one line, not an empty-state
  // block; groups with items keep their panel. Omitting the sections entirely
  // would hide where Revisions/Waiting/Assigned live.
  const slot = (rows, title, none, words, note) => {
    const shown = filter ? rows.filter((t) => t.project_id === filter.pid) : rows;
    const count = filter ? `${shown.length} in ${filter.name}` : shown.length;
    if (shown.length) return panel(title, count, workTable(ctx, shown, words), note);
    return filter ? h('p', { class: 'empty-line' }, `${none} in ${filter.name}${data.truncated ? ' among the tasks read' : ''}. `, h('span', { class: 'nav-count' }, count))
      : h('p', { class: 'empty-line' }, none + '.');
  };
  const reviewNote = data.to_review_note ? h('p', { class: 'small muted', 'data-to-review-note': 'true' }, data.to_review_note) : null;
  // The server lists at most 100 rows and says when it cut them: a filtered list may then lack rows of its project.
  const cutNote = () => (filter && data.truncated ? h('p', { class: 'small', 'data-work-cut': '' },
    `My work could not list everything, so ${filter.name} may have more than is shown here. `,
    h('a', { href: ctx.href('/p/' + filter.pid) }, `Open ${filter.name}'s Tasks page.`)) : null);
  const taskLists = () => (filter && !filter.read
    ? [h('div', { class: 'banner', 'data-work-unread': filter.pid }, unreadReason(ctx, filter.pid))]
    : [cutNote(), slot(revisions, 'Revisions requested', 'No revisions requested', { emptyTitle: 'No revisions requested', emptyBody: 'When a reviewer asks for changes to your work, it appears here first.' }),
      reviewNote,
      slot(data.to_review, 'Waiting for your review', 'Nothing to review', { emptyTitle: 'Nothing to review', emptyBody: 'Contributions to projects you own appear here until you approve them or request changes.' }, 'Stays here until you act — no reminder needed'),
      slot(assigned, 'Assigned to you', 'Nothing assigned', { emptyTitle: 'Nothing assigned', emptyBody: 'Claim a task from a project to start work on it.' })]).filter(Boolean);
  const control = () => filterControl({ filter, readable, open, last, set, toggle });

  let nextNode = next();
  let controlNode = control();
  let listNodes = taskLists();
  const head = pageHead({ title: 'My work', lede: lede(), key: key(), actions: nextNode });

  // Draws the filter in place: no read, and every node a filter does not change stays the same node. Focus goes
  // back to the control used, or to the first button when the select is gone.
  function redraw(used) {
    head.querySelector('p').textContent = lede();
    setPageKey(head, key());
    if (nextNode) { const drawn = next(); nextNode.replaceWith(drawn); nextNode = drawn; }
    const drawnLists = taskLists();
    listNodes.slice(1).forEach((node) => node.remove());
    listNodes[0].replaceWith(...drawnLists);
    listNodes = drawnLists;
    const drawnControl = control();
    controlNode.replaceWith(drawnControl);
    controlNode = drawnControl;
    const wanted = used === 'select' && (filter || open) ? 'select' : 'button';
    const buttons = controlNode.querySelectorAll('button');
    (wanted === 'select' ? controlNode.querySelector('select') : buttons[used === 'toggle' ? buttons.length - 1 : 0]).focus();
  }
  function set(pid, used) {
    filter = filterOn(pid);
    open = false;
    if (typeof ctx.setQuery === 'function') ctx.setQuery(filter ? { project: encodeProjectFilter(filter.pid) } : {}, view);
    redraw(used);
  }
  function toggle() { open = !open; redraw('toggle'); }

  return h('div', { class: 'stack' },
    head,
    controlNode,
    incomplete ? h('div', { class: 'banner' }, 'Some projects could not be read just now, or there is more work than one page shows. Open a project to see all of its tasks.') : null,
    waitingOnYouPanel(ctx, data.waiting_on_you),
    interviewNotices(ctx, data.interview_notices, true),
    (data.agent_credential_warnings || []).length ? panel('Agent credentials expiring', data.agent_credential_warnings.length,
      h('div', { class: 'panel-body stack' },
        h('ul', null, data.agent_credential_warnings.map((warning) => h('li', { 'data-expiry-warning': warning.expiry_warning },
          h('strong', null, warning.agent_name), ' expires ', time(warning.expires_at),
          warning.expiry_warning === 'urgent' ? h('span', { class: 'chip crit' }, 'Urgent') : null))),
        h('a', { href: ctx.href('/agents') }, 'Open My agents'))) : null,
    data.owner_attention ? h('section', { class: 'panel', 'aria-label': 'Owner work' },
      h('div', { class: 'panel-body row' },
        h('a', { href: ctx.href('/owner/todos') }, `${data.owner_attention.open_todos} open owner to-do(s)`),
        data.owner_attention.unread_replies ? h('a', { href: ctx.href('/owner/todos?status=replies') },
          `${data.owner_attention.unread_replies} unread owner reply(s)`) : null)) : null,
    agentPromptPanel(ctx, data),
    contributions,
    agentsPanel,
    listNodes);
}

// "Copy prompt for my agent": one button per agent the person owns. The server builds
// each prompt from this same My work data (ids, states and actions it derives; titles
// only as sanitised labels; never a secret). A person who can only view gets a
// read-only status summary instead, and an agent with no projects gets only a short
// "no projects yet" note (kind "empty") pointing its owner at My agents.
const PROMPT_WHAT = { status: 'Status summary', empty: 'Note' };
export function agentPromptPanel(ctx, data) {
  const prompts = data.agent_prompts || [];
  const idle = prompts.filter((p) => p.kind === 'empty');
  const body = prompts.length
    ? h('div', { class: 'panel-body stack' },
      h('p', { class: 'small muted' }, 'Paste into the agent’s chat in its folder. The agent first checks its own list in Orchestra and reports any difference to you before acting.'),
      h('div', { class: 'copy-row' }, prompts.map((p) => copyButton(p.label, p.text, { ariaLabel: p.label, what: PROMPT_WHAT[p.kind] || 'Prompt' }))),
      prompts.length > idle.length ? h('p', { class: 'small muted' }, prompts.filter((p) => p.kind !== 'empty').map((p) => `${p.agent_name}: ${p.items} item(s)${p.omitted ? ` (+${p.omitted} more)` : ''}`).join(' · '),
        data.generated_at ? [' · snapshot ', time(data.generated_at)] : null) : null,
      idle.length ? h('p', { class: 'small muted' }, `${idle.map((p) => p.agent_name).join(', ')}: no projects yet. `,
        h('a', { href: ctx.href('/agents') }, 'Grant one on Agents'), ' to give it work.') : null)
    : h('div', { class: 'panel-body' }, h('p', { class: 'small muted' }, 'You have no agents yet. ',
      h('a', { href: ctx.href('/agents') }, 'Add one on Agents'), ' to copy a prompt with this work for it.'));
  return h('section', { class: 'panel', 'aria-labelledby': 'h-agent-prompts' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small', id: 'h-agent-prompts' }, 'Copy prompt for my agent')), body);
}

export async function welcome(ctx) {
  // What "start a project" means depends on the server (session.project_create).
  const session = await ctx.api.current().catch(() => null);
  const mode = (session && session.project_create) || 'create';
  const start = {
    create: ['Create a project for a piece of work. You become its owner and can invite colleagues and agents with a role: viewer, contributor, coordinator or owner.', 'Create a project'],
    register: ['On this server an operator creates a project on the coordination host (admin.py add-project NAME). You then register it here: you become its owner and add colleagues and agents with a role.', 'Register a project'],
    'operator-only': ['On this server an operator creates a project on the coordination host and a superuser registers it. Ask an operator or a superuser; they then add you as a member.', null],
  }[mode] || [];
  const create = start[1] ? h('a', { class: 'btn primary', href: ctx.href('/projects') }, start[1]) : null;
  return h('div', { class: 'stack' },
    pageHead({ title: `Welcome, ${ctx.me.display_name}`, lede: 'Orchestra keeps a team’s tasks, contributions and reviews in one shared record — for people and agents alike.' }),
    h('div', { class: 'steps' },
      h('section', { class: 'step' }, h('h2', { class: 'small' }, 'Start a project'),
        h('p', { class: 'muted' }, start[0]), create ? h('div', null, create) : null),
      h('section', { class: 'step' }, h('h2', { class: 'small' }, 'Join an existing project'),
        h('p', { class: 'muted' }, 'Projects are private. Ask a project owner to add you — tell them your username:'),
        h('p', null, h('code', null, (ctx.me.username || ctx.me.id)))),
      h('section', { class: 'step' }, h('h2', { class: 'small' }, 'How work flows'),
        h('p', { class: 'muted' }, 'Define a task → someone claims it → they deliver a contribution → an owner reviews it, requesting changes or approving → it is integrated and deployed. Each of the six completion facts is recorded separately.'))));
}

// "Create a project" for an account a superuser granted that, and for a superuser. The
// project is made on the server and registered in one step; the creator is its owner.
// `creation` is the session's project_host_create: null where the server has no host.
export function hostCreatePanel(ctx, creation) {
  if (!creation || !(creation.allowed || creation.reason === 'limit' || creation.reason === 'server-limit')) return null;
  const numbers = creation.limit == null ? null : `You have created ${creation.used} of the ${creation.limit} projects you may have at one time. Archiving one frees a place.`;
  if (!creation.allowed) {
    // Two different limits: this account's own, and the server's (an operator's setting).
    const why = creation.reason === 'server-limit'
      ? 'This server is at its limit of projects, so no new one can be created. Ask an operator of the server to raise the limit or to make room.'
      : [numbers, ' Ask a superuser to raise the limit.'];
    return h('section', { class: 'panel', id: 'host-create' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Create a project')),
      h('div', { class: 'panel-body' }, h('p', { class: 'small muted' }, why)));
  }
  const status = h('div', { class: 'banner crit', role: 'alert', hidden: true });
  // "You already have project X": a notice with the way to it, not an error on the name.
  const yours = h('div', { class: 'banner', role: 'status', id: 'host-create-yours', hidden: true });
  const form = h('form', { class: 'form', novalidate: true },
    h('p', { class: 'small muted' }, 'This creates the project on the server and makes you its owner. It can take from a few seconds to a few minutes: the more projects the server holds, the longer. Keep this page open. You then set it up step by step.', numbers ? ' ' + numbers : ''),
    status, yours,
    field({ id: 'new_project_id', label: 'Project name', hint: '2–24 lowercase letters or digits, beginning with a letter. It becomes the start of every task id and cannot be changed.', required: true, maxlength: 24 }),
    field({ id: 'new_project_name', label: 'Display name (optional)', hint: 'Defaults to the project name.', maxlength: 64 }),
    h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Create project')));
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const values = formValues(form);
    const projectId = values.new_project_id.trim();
    if (!/^[a-z][a-z0-9]{1,23}$/.test(projectId)) return setFieldError(form, 'new_project_id', 'Enter 2–24 lowercase letters or digits, beginning with a letter.');
    setFieldError(form, 'new_project_id', '');
    status.hidden = true;
    yours.hidden = true;
    const created = await act(form.querySelector('button'), () => ctx.api.createHostProject(projectId, values.new_project_name.trim()), {
      success: 'Project created',
      onError: (e) => {
        // A creation that stopped half way: the server's sentence names the project and says who must act.
        if (e.status === 409 && e.detail && e.detail.state === 'incomplete') { status.replaceChildren(e.message); status.hidden = false; return true; }
        // The project is this account's own already (the server says so to its creator only).
        if (e.status === 409 && e.detail && e.detail.state === 'yours' && e.detail.project === projectId) {
          yours.replaceChildren(e.message, ' ', h('a', { href: ctx.href('/p/' + projectId) }, 'Open ' + projectId));
          yours.hidden = false;
          return true;
        }
        // Another project is being created: nothing was done, and the same request can be sent again.
        if (e.status === 503 && e.code === 'busy') { status.replaceChildren(e.message); status.hidden = false; return true; }
        if (e.status === 422 || e.status === 409 || e.status === 403) { setFieldError(form, 'new_project_id', e.message); return true; }
        return false;
      },
    });
    if (created) { await ctx.refreshProjects(); ctx.go('/p/' + created.id + '/setup'); }
  });
  return h('section', { class: 'panel', id: 'host-create' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Create a project')), h('div', { class: 'panel-body' }, form));
}

// Superuser only: project creations that run, stopped or finished without being registered,
// so that none is forgotten; and how full the server is.
const CREATION_CHIPS = { running: ['Being created', 'plain'], incomplete: ['Did not finish', 'warn'], stalled: ['Did not start', 'warn'],
  damaged: ['Record damaged', 'warn'], 'not-a-record': ['Not a creation record', 'warn'], 'created-unregistered': ['Made, not registered', 'warn'],
  'unrecorded-unregistered': ['On the server, not registered', 'warn'] };
// Registrable from the list: finished, and nothing is registered here under the name.
const REGISTRABLE = ['created-unregistered', 'unrecorded-unregistered'];
// Why projects without a creation record are not listed (kittrial-5bb.198), as the server says it.
const UNLISTED = {
  unknown: 'Projects on the server without a creation record could not be listed just now. Reload the page to try again.',
  unavailable: 'This server cannot list its projects that have no creation record; such a project is still registered by its name below.',
};
// `onRegister(name)`, when given, fills the register form with a finished project's name (kittrial-5bb.198); the
// superuser still registers it there. Nothing is registered from this list.
export async function incompleteCreations(ctx, { onRegister } = {}) {
  if (!ctx.me.superuser) return null;
  const found = await ctx.api.projectCreations().catch(() => null);
  const items = [...((found && found.items) || []), ...((found && found.unregistered) || []), ...((found && found.unrecorded) || [])];
  const server = found && found.server;
  const unlisted = found && UNLISTED[found.host_projects];
  if (!items.length && !server && !unlisted) return null;
  const needing = items.filter((item) => item.state !== 'running').length;
  return h('section', { class: 'panel', id: 'incomplete-creations' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Projects on the server ', needing ? h('span', { class: 'nav-count' }, needing) : null)),
    h('div', { class: 'panel-body stack' },
      unlisted ? h('p', { class: 'small', id: 'unrecorded-unlisted' }, unlisted) : null,
      server ? h('p', { class: 'small', id: 'server-usage' }, server.used == null ? '' : `This server holds ${server.used} of the ${server.limit} project databases its operator allows. `, h('span', { class: 'muted' }, server.note || '')) : null,
      items.length ? h('p', { class: 'small muted' }, 'Nothing is registered here for any of these, and each name is held. An operator acts on the server; this page does not run anything.') : null,
      items.map((item) => {
        const [label, tone] = CREATION_CHIPS[item.state] || [item.state, 'warn'];
        // `by` is "host" for a project an operator made with admin.py add-project (kittrial-5bb.176): no web
        // account started it, so the card does not say one did (kittrial-5bb.198).
        const origin = item.state === 'unrecorded-unregistered' ? ['Made on the server; no creation record says by whom or when']
          : item.by === 'host' ? ['Started on the server by an operator (admin.py add-project)']
            : ['Started from the web interface by ', item.by_name || item.by || 'unknown'];
        return h('div', { class: 'card', 'data-creation': item.project, 'data-state': item.state, 'data-by': item.state === 'unrecorded-unregistered' ? 'unknown' : item.by === 'host' ? 'host' : 'web' },
          h('div', { class: 'toolbar' }, h('h2', { class: 'small mono' }, item.project), h('span', { class: 'chip ' + tone }, label)),
          h('p', { class: 'small' }, ...origin, item.started_at ? [' ', time(item.started_at)] : null, item.stage && item.state !== 'running' ? `; stopped at the step “${item.stage}”.` : '.'),
          item.what ? h('p', { class: 'small muted' }, item.what) : null,
          item.finish ? [h('p', { class: 'small muted' }, 'To finish it:'), h('pre', { class: 'json' }, item.finish)] : null,
          item.remove ? [h('p', { class: 'small muted' }, item.state === 'stalled' ? 'To remove it (nothing was made, so the name is free again):' : item.state === 'damaged' ? 'To set the damaged record aside (it is kept, and nothing else is touched):' : 'To remove it (the name stays retired):'), h('pre', { class: 'json' }, item.remove)] : null,
          REGISTRABLE.includes(item.state) && onRegister ? h('div', null, h('button', { type: 'button', 'aria-label': 'Fill the register form with ' + item.project,
            onclick: () => onRegister(item.project) }, 'Register…')) : null);
      })));
}

export async function directory(ctx) {
  await ctx.refreshProjects();
  const session = await ctx.api.current().catch(() => null);
  const mode = (session && session.project_create) || 'create';
  const showArchived = h('input', { type: 'checkbox', id: 'show-archived' });
  const archivedToggle = h('label', { class: 'check', for: 'show-archived' }, showArchived, 'Show archived projects');
  const list = h('div');
  const draw = () => {
    const items = ctx.projects.filter((p) => showArchived.checked || !p.archived);
    list.replaceChildren(items.length ? h('div', { class: 'cards' }, items.map((p) => p.usable === false
      // A project with no canonical Beads project behind it: never a link to task pages.
      ? h('div', { class: 'card' },
        h('div', { class: 'toolbar' }, h('h2', { class: 'small' }, p.name), roleTag(p.role), h('span', { class: 'chip warn' }, 'Not usable'), p.archived ? h('span', { class: 'chip plain' }, 'Archived') : null),
        h('p', { class: 'small muted' }, p.unusable_reason || 'This project cannot be used on this server.'),
        p.archived ? null : h('div', null, h('button', { type: 'button', onclick: async (event) => {
          if (await act(event.currentTarget, () => ctx.api.archiveProject(p.id), { success: 'Project archived' })) { await ctx.refreshProjects(); draw(); }
        } }, 'Archive')))
      : h('a', { class: 'card', href: ctx.href('/p/' + p.id) },
      h('div', { class: 'toolbar' }, h('h2', { class: 'small' }, p.name), roleTag(p.role), p.archived ? h('span', { class: 'chip plain' }, 'Archived') : null),
      p.description ? h('p', { class: 'small muted' }, p.description) : null,
      h('div', { class: 'card-stats' }, h('span', null, h('b', null, (p.members || []).length), ' members'), h('span', null, 'Created ', time(p.created_at)))))) :
      empty('No projects yet', 'Create one below, or ask a project owner to add you.'));
  };
  showArchived.addEventListener('change', draw);
  draw();

  const hostLine = 'On this server a project is created on the coordination host by an operator, with admin.py add-project NAME.';
  if (mode !== 'create') {
    let panel;
    // A superuser's upgrade check: records this server will not serve, with who created
    // each one and who its members are.
    const review = h('div');
    const drawReview = async () => {
      const found = mode === 'register' ? await ctx.api.unconfirmedProjects().catch(() => null) : null;
      const items = (found && found.items) || [];
      const who = (u) => (u.username || u.id);
      review.replaceChildren(items.length ? h('section', { class: 'panel' },
        h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Projects to confirm or archive ', h('span', { class: 'nav-count' }, items.length))),
        h('div', { class: 'panel-body stack' },
          h('p', { class: 'small muted' }, 'These project records were made by an older kit and cannot be used until you decide. Confirming keeps the current members; archiving retires the record. Removing a member or revoking a credential still works on them.'),
          items.map((p) => h('div', { class: 'card' },
            h('div', { class: 'toolbar' }, h('h2', { class: 'small' }, p.name), h('span', { class: 'mono' }, p.id), h('span', { class: 'chip warn' }, p.kind === 'unconfirmed' ? 'Needs confirmation' : 'Not usable')),
            h('p', { class: 'small muted' }, p.reason),
            h('p', { class: 'small' }, 'Created by ', who(p.created_by), p.created_at ? [' ', time(p.created_at)] : null, '. Members: ', p.members.length ? p.members.map((m) => `${who(m)} (${m.role})`).join(', ') : 'none', '.'),
            h('div', { class: 'actions' },
              p.kind === 'unconfirmed' ? h('button', { type: 'button', class: 'primary', onclick: async (event) => {
                const button = event.currentTarget;
                const ok = await confirmDialog({ title: `Confirm “${p.name}” (${p.id})?`, body: `It will use the canonical project ${p.id} again. Created by ${who(p.created_by)}. These members keep their access: ${p.members.length ? p.members.map((m) => `${who(m)} (${m.role})`).join(', ') : 'none'}. Your confirmation is recorded.`, confirmLabel: 'Confirm project' });
                if (ok && await act(button, () => ctx.api.confirmProject(p.id), { success: 'Project confirmed' })) { await ctx.refreshProjects(); draw(); drawReview(); }
              } }, 'Confirm') : null,
              h('button', { type: 'button', onclick: async (event) => {
                const button = event.currentTarget;
                const ok = await confirmDialog({ title: `Archive “${p.name}”?`, body: 'The record is retired. Members keep read access to it; nothing is deleted.', confirmLabel: 'Archive project', danger: true });
                if (ok && await act(button, () => ctx.api.archiveProject(p.id), { success: 'Project archived' })) { await ctx.refreshProjects(); draw(); drawReview(); }
              } }, 'Archive')))))) : '');
    };
    await drawReview();
    let fillRegister = null;
    if (mode === 'register') {
      const register = h('form', { class: 'form', novalidate: true },
        h('p', { class: 'small muted' }, hostLine + ' Register it here with that NAME to use it in the web interface. Registering makes you its owner and gives nobody else access: add members afterwards.'),
        field({ id: 'project_id', label: 'Canonical project name', hint: 'The NAME given to admin.py add-project: 2–24 lowercase letters or digits, beginning with a letter.', required: true, maxlength: 24 }),
        field({ id: 'name', label: 'Display name (optional)', hint: 'Defaults to the canonical name.', maxlength: 64 }),
        h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Register project')));
      register.addEventListener('submit', async (event) => {
        event.preventDefault();
        const { project_id: projectId, name } = formValues(register);
        if (!/^[a-z][a-z0-9]{1,23}$/.test(projectId.trim())) return setFieldError(register, 'project_id', 'Enter the canonical name: 2–24 lowercase letters or digits, beginning with a letter.');
        setFieldError(register, 'project_id', '');
        const created = await act(register.querySelector('button'), () => ctx.api.registerProject(projectId.trim(), name.trim()), { success: 'Project registered', onError: (e) => { if (e.status === 422 || e.status === 409) { setFieldError(register, 'project_id', e.message); return true; } return false; } });
        if (created) { await ctx.refreshProjects(); ctx.go('/p/' + created.id + '/setup'); }
      });
      // From the list of projects made on the server and not registered (kittrial-5bb.198): the name is filled
      // in and nothing is sent; the superuser registers it with the button of this form.
      fillRegister = (projectId) => {
        const input = register.querySelector('#project_id');
        input.value = projectId;
        setFieldError(register, 'project_id', '');
        if (register.scrollIntoView) register.scrollIntoView({ block: 'center' });
        if (input.focus) input.focus();
      };
      panel = register;
    } else {
      panel = h('p', { class: 'small muted' }, hostLine + ' A superuser then registers it in the web interface and adds members. Ask an operator or a superuser.');
    }
    return h('div', { class: 'stack' },
      pageHead({ title: 'Projects', lede: ctx.me.superuser ? 'As a superuser you can see every project.' : 'Projects you are a member of.' }),
      h('div', { class: 'toolbar' }, archivedToggle),
      list,
      review,
      await incompleteCreations(ctx, { onRegister: fillRegister }),
      hostCreatePanel(ctx, session && session.project_host_create),
      h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, mode === 'register' ? 'Register a project' : 'New project')), h('div', { class: 'panel-body' }, panel)));
  }

  const form = h('form', { class: 'form', novalidate: true },
    field({ id: 'name', label: 'Project name', hint: '2–64 characters: letters, digits, spaces, dot, dash or underscore.', required: true, maxlength: 64 }),
    h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Create project')));
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const { name } = formValues(form);
    if (name.trim().length < 2) return setFieldError(form, 'name', 'Enter a name of at least 2 characters.');
    setFieldError(form, 'name', '');
    const created = await act(form.querySelector('button'), () => ctx.api.createProject(name.trim()), { success: 'Project created', onError: (e) => { if (e.status === 422) { setFieldError(form, 'name', e.message); return true; } return false; } });
    if (created) { await ctx.refreshProjects(); ctx.go('/p/' + created.id + '/setup'); }
  });

  return h('div', { class: 'stack' },
    pageHead({ title: 'Projects', lede: ctx.me.superuser ? 'As a superuser you can see every project.' : 'Projects you are a member of.' }),
    h('div', { class: 'toolbar' }, archivedToggle),
    list,
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'New project')), h('div', { class: 'panel-body' }, form)));
}
