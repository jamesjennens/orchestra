// Personal agents: each belongs to the person who runs it. Nothing polls; when the
// owner opens this page they see which agent has something to do and which folder to
// open in VS Code to resume it. Agents themselves read work over the REST API.
import { h, time, ago, toast, copyText, copyButton, confirmDialog } from '../dom.js';
import { pageHead, setPageKey, empty, field, setFieldError, formValues, act, errorState, serverSaid, describe, loading, idBadge, matchesEntityFilter } from '../ui.js';
import * as setupText from '../agentSetup.js';
import { expiryLine, expiryWindow, extensionButton } from '../credentialLifetime.js';
import { SESSION_IDLE_WARNING_EVENT } from '../api.js';
import { historyPanel } from '../agentHistory.js';
import { loadAllAgents, supersededKeys, newestWorkingKeys, revokeOrder, extendTargets, runBatch, sortAgents, soonestExpiry, isoOf, revokeSelection,
  works, signInState, endDate, latestEnd, expiringSummary, canExtendScope, SEARCH_QUERY_MS, readAgentSort, agentsPageQuery, rowTarget } from '../agentsBulk.js';

export const ATTENTION = {
  'not-awake': ['Not awake', 'crit'],
  feedback: ['Has feedback to act on', 'warn'],
  // kittrial-5bb.237 (G2): the server distinguishes a FAILED work read (`error`)
  // from an INCOMPLETE one (`unknown`); neither is idle, so an agent whose work
  // could not be read is never headed "Could take more work".
  error: ['Could not read its work', 'crit'],
  unknown: ['Work read incomplete', 'warn'],
  idle: ['Could take more work', ''],
  working: ['Working', ''],
  waiting: ['Waiting for review', 'ok'],
  blocked: ['Blocked', 'crit'],
};

// The server reports attention as { state, summary, counts }; the prototype's mock
// uses a flat word. One card shape serves both.
const SERVER_ATTENTION = { 'not-awake': 'not-awake', 'changes-requested': 'feedback', error: 'error', unknown: 'unknown', 'not-computed': 'unknown', blocked: 'blocked', 'waiting-review': 'waiting', 'waiting-integration': 'waiting', working: 'working', idle: 'idle' };
export function attentionOf(agent) {
  if (typeof agent.attention === 'string') return agent.attention;
  return SERVER_ATTENTION[agent.attention && agent.attention.state] || 'idle';
}

function normalize(ctx, agent) {
  if (typeof agent.attention === 'string') return agent;
  const byId = Object.fromEntries((ctx.projects || []).map((p) => [p.id, p]));
  const attention = agent.attention || {};
  return {
    ...agent,
    server: true,
    display_name: agent.display_name || agent.name,
    attention: attentionOf(agent),
    summary: attention.summary || null,
    claimable: (attention.counts && attention.counts.claimable) || 0,
    items: agent.items || [],
    projects: (agent.projects || []).map((p) => (typeof p === 'string' ? { id: p, name: (byId[p] || {}).name || p, role: 'granted' } : p)),
    disabled: agent.enabled === false,
  };
}

export function attentionChip(state) {
  const [label, tone] = ATTENTION[state] || [state, ''];
  return h('span', { class: 'chip ' + tone }, label);
}

async function copy(text, what) {
  if (await copyText(text)) toast(what + ' copied'); else toast('Select the text and press Ctrl+C to copy');
}

// The same instruction in both modes: the setup dialog writes .orchestra/AGENT.md and
// this prompt tells the agent to read exactly that file.
export function resumePrompt(agent) {
  return setupText.resumePrompt(agent.display_name || agent.name);
}

// Only the agent's owner (or a superuser) may set up its folder or issue it a secret;
// the server enforces the same rule (a non-owner gets 404 from /v1/agents/{id}).
function ownerId(raw) {
  return raw.owner || raw.owner_id || raw.agent_of;
}

function ownedBy(ctx, raw) {
  return Boolean(ctx.me && ownerId(raw) === ctx.me.id);
}

function manages(ctx, raw) {
  const owner = ownerId(raw);
  return Boolean(ctx.me && (ctx.me.superuser || owner === ctx.me.id));
}

// Only “Mine” when a superuser could also see other owners' agents, or when this
// list already shows more than one owner (kittrial-5bb.561; kept for unit checks — the
// page itself now decides caller-level in mineShown(), stable across pages).
export function ownersOf(agents) {
  return [...new Set((agents || []).map((a) => ownerId(a)).filter(Boolean))];
}

export function showMineFilter(ctx, agents) {
  return Boolean(ctx.me && (agents || []).length && (ctx.me.superuser || ownersOf(agents).length > 1));
}

// kittrial-5bb.522 slice 3: the Agents tab's filters (PROJECT_CROSS_SECTION_DESIGN.md §3.2). They are view filters
// only: each narrows the rows already read and none of them widens a read or adds one. The one extra read is the
// project's own agents list, for a project the server says the viewer owns (role owner or superuser, the same word
// project.js isOwner reads; GET /v1/projects/{pid}/agents needs project.admin, which those roles hold).
export const ONLINE_MINUTES = 15;
export const AGENT_FILTER_KEYS = ['project', 'owner', 'role', 'online', 'notin'];
export const ownsProject = (project) => Boolean(project) && ['owner', 'superuser'].includes(project.role);
const ALL = 'all';
// The route's own maximum page (MAX_PAGE, http_service.py; a larger limit is refused 422): 14 agents, or 100, are on
// one page (kittrial-5bb.636). The route's cap is not raised.
export const AGENT_PAGE = 100;
const projectIdsOf = (raw) => (raw.projects || []).map((p) => (typeof p === 'string' ? p : p && p.id)).filter(Boolean);
// Online: last_seen_at within ONLINE_MINUTES of `now`. No last_seen_at, or one that cannot be read, is not online.
export function isOnline(raw, now = Date.now()) {
  const seen = raw && raw.last_seen_at ? Date.parse(raw.last_seen_at) : NaN;
  return Number.isFinite(seen) && now - seen <= ONLINE_MINUTES * 60 * 1000;
}
// What the agent is in project `pid`: 'coordinator' (it holds a coordinator grant there, with effect or not),
// 'member' (it works there without one), or null (it is not in the project). An own agent's read carries
// `coordinates` ([{project, effective}]); a row of the project's own list carries `coordinator` (null or a grant).
export function roleIn(raw, pid, { inProject } = {}) {
  if (!raw || !pid) return null;
  const listed = inProject === true || projectIdsOf(raw).includes(pid);
  if (!listed) return null;
  if (raw.coordinator) return 'coordinator';
  if (Array.isArray(raw.coordinates) && raw.coordinates.some((c) => c && c.project === pid)) return 'coordinator';
  return 'member';
}
// The filters, read from the page's query. A key that is absent takes its default: owner `all` (every agent the
// server returned for the caller; kittrial-5bb.636 — Mine hid other owners' agents with no visible way to them), project the
// remembered project when the viewer still holds it, the rest `all`. An explicit `project=all` overrides the
// remembered one, so "show all" survives a reload.
export function readAgentFilters(query, { remembered = null, held = [] } = {}) {
  const get = (k) => { const v = query && typeof query.get === 'function' ? query.get(k) : null; return v === null || v === '' ? null : v; };
  const project = get('project') || (remembered && held.includes(remembered) ? remembered : ALL);
  const role = ['coordinator', 'member'].includes(get('role')) ? get('role') : ALL;
  const online = ['online', 'quiet'].includes(get('online')) ? get('online') : ALL;
  const status = STATUSES.includes(get('status')) ? get('status') : ALL;
  return { project, owner: get('owner') || ALL, role, online, notin: get('notin') === '1', kind: get('kind') || ALL, status };
}
// kittrial-5bb.630 J3: what an agent runs in, as its card says it (the tool, or 'Agent'); its status, the attention
// state the card shows, or Disabled.
export const kindOf = (a) => (a && typeof a.tool === 'string' && a.tool.trim()) || 'Agent';
export const STATUSES = [...Object.keys(ATTENTION), 'disabled'];
const statusMatches = (a, status) => (status === 'disabled' ? a.enabled === false : attentionOf(a) === status);
const statusLabel = (status) => (status === 'disabled' ? 'Disabled' : ATTENTION[status][0]);
// The query that says the filters again: only what a reload needs, so an unfiltered page has a bare /agents.
export function agentFilterQuery(f, { remembered = null } = {}) {
  const q = {};
  if (f.project !== ALL || remembered) q.project = f.project;
  if (f.owner !== ALL) q.owner = f.owner;
  if (f.project !== ALL && f.role !== ALL) q.role = f.role;
  if (f.online !== ALL) q.online = f.online;
  if (f.project !== ALL && f.notin) q.notin = '1';
  if (f.kind && f.kind !== ALL) q.kind = f.kind;
  if (f.status && f.status !== ALL) q.status = f.status;
  return q;
}
// Each filter on its own row set. `ownerShown` is false where the Owner choice is not offered (one owner, not a
// superuser): the list is then the viewer's own whatever the value.
export function filterAgents(items, f, { me, ownerShown = true, now = Date.now() } = {}) {
  return (items || []).filter((a) => {
    if (ownerShown && f.owner !== ALL) {
      const want = f.owner === 'mine' ? me && me.id : f.owner;
      if (ownerId(a) !== want) return false;
    }
    if (f.project !== ALL) {
      const role = roleIn(a, f.project);
      if (!role) return false;
      if (f.role !== ALL && role !== f.role) return false;
    }
    if (f.online === 'online' && !isOnline(a, now)) return false;
    if (f.online === 'quiet' && isOnline(a, now)) return false;
    if (f.kind && f.kind !== ALL && kindOf(a) !== f.kind) return false;
    if (f.status && f.status !== ALL && !statusMatches(a, f.status)) return false;
    return true;
  });
}
// The rows of other people's agents in the chosen project, from the project's own list (read-only here): the
// agents not already among the loaded rows, narrowed by Role here and Online. The Owner choice narrows them only
// when it names one owner.
export function projectOnlyRows(projectRows, loadedIds, f, { me, now = Date.now() } = {}) {
  return (projectRows || []).filter((a) => a && !loadedIds.has(a.id) && !(me && ownerId(a) === me.id)
    && (f.owner === ALL || f.owner === 'mine' || ownerId(a) === f.owner)
    && (f.role === ALL || roleIn(a, f.project, { inProject: true }) === f.role)
    && (f.online === ALL || (f.online === 'online') === isOnline(a, now))
    && (!f.kind || f.kind === ALL || kindOf(a) === f.kind)
    && (!f.status || f.status === ALL || statusMatches(a, f.status)));
}
// The words of the "Showing" line, one per filter that narrows the list; empty when nothing narrows it.
export function showingParts(f, { me, ownerShown = true, projectName = (pid) => pid, ownerName = (uid) => uid } = {}) {
  const parts = [];
  if (ownerShown && f.owner !== ALL) parts.push(f.owner === 'mine' || (me && f.owner === me.id) ? 'your agents' : `agents of ${ownerName(f.owner)}`);
  if (f.project !== ALL) {
    parts.push('in ' + projectName(f.project));
    if (f.role === 'coordinator') parts.push('coordinator here');
    if (f.role === 'member') parts.push('here without a coordinator grant');
    if (f.notin) parts.push('with your agents not in ' + projectName(f.project));
  }
  if (f.online === 'online') parts.push(`seen in the last ${ONLINE_MINUTES} minutes`);
  if (f.online === 'quiet') parts.push('not seen recently');
  if (f.kind && f.kind !== ALL) parts.push('running in ' + f.kind);
  if (f.status && f.status !== ALL) parts.push('status: ' + statusLabel(f.status));
  return parts;
}
// R6 (the one-route rule): adding an agent to a project, from this page's "Add to <project>" or its projects form,
// is always ctx.api.updateAgent(agent.id, { projects }) — PATCH /v1/agents/{aid}, the route the server checks.
export function saveAgentProjects(ctx, agentId, projects) {
  return ctx.api.updateAgent(agentId, { projects });
}
export function addToProject(ctx, raw, pid) {
  const ids = projectIdsOf(raw);
  return saveAgentProjects(ctx, raw.id, ids.includes(pid) ? ids : ids.concat([pid]));
}

function ownerLine(agent) {
  // n1(a) (kittrial-5bb.561 r2): the agent_view payload (http_auth.py agent_view) always
  // carries owner/owner_display_name, so the shared card never prints 'unknown owner · no id'
  // from a real My work payload; the fallback stays for payloads that lack them
  // (the demo mock agentView uses owner_id/owner_name only).
  // kittrial-5bb.583: show both owner account id and agent id as monospace copyable text.
  const name = agent.owner_display_name || agent.owner_name || ownerId(agent) || 'unknown owner';
  const oid = ownerId(agent);
  const parts = [name];
  if (oid && oid !== name) {
    parts.push(' (', idBadge(oid, { what: 'Account ID' }), ')');
  } else if (oid) {
    parts.splice(0, 1, idBadge(oid, { what: 'Account ID' }));
  }
  parts.push(' · ', agent.id ? idBadge(agent.id, { what: 'Agent ID' }) : 'no id');
  return parts;
}

function hasActed(raw) {
  // The cheapest existing fact that means “has acted” (kittrial-5bb.561): an agent
  // that has called in even once carries last_seen_at (http_auth.py agent_view,
  // stamped on each successful credential call). actor is always present (it names
  // the attribution label) so it cannot mean this; agent_history would.
  return Boolean(raw && raw.last_seen_at);
}

// What an agent may do (kittrial-5bb.208). The server keeps it on the agent record: `scopes`, and in
// `scopes_source` where that is known from (`set`, `inferred` from its working credentials for an agent
// made before the record kept it, or `unknown`: scopes is null and a new secret needs a choice).
// The per-agent claim limit's editable bounds (kittrial-5bb.276), kept beside the
// service's own claim_limit.LIMIT_MIN / LIMIT_MAX so the field cannot offer a value
// the route would refuse.
export const CLAIM_LIMIT_MIN = 1;
export const CLAIM_LIMIT_MAX = 50;

export const SCOPES = [['read', 'Read (every agent can read)'], ['tasks', 'Claim and change tasks'], ['records', 'File and change records'], ['checkpoints', 'Write checkpoints'],
  ['reviews', 'Deliver and review (needed to deliver at all)'], ['feedback', 'Send feedback'], ['proposals', 'Propose requirements']];
const scopeNames = (scopes) => (Array.isArray(scopes) && scopes.length ? scopes.join(', ') : 'nothing beyond reading');
const sameScopes = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((s) => b.includes(s));
const credentialsOf = (raw) => (Array.isArray(raw.credentials) ? raw.credentials.filter((c) => c && typeof c === 'object') : []);
const calendar = new Intl.DateTimeFormat(undefined, {
  year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit',
});
function calendarTime(value, relative = false) {
  const iso = isoOf(value);
  if (!iso) return 'unknown';
  const label = calendar.format(new Date(iso));
  return h('time', { datetime: iso, title: label }, relative ? [Date.parse(iso) <= Date.now() ? 'is due now' : ago(iso), ' (', label, ')'] : label);
}

function urgentEnd(keys) {
  if (!keys.some(c => c.expiry_warning === 'urgent')) return '';
  const end = soonestExpiry({ credentials: keys });
  if (end === null) return '';
  const when = end <= Date.now() ? 'is due now' : 'ends ' + ago(new Date(end).toISOString());
  return (keys.length === 1 ? ' and ' : ', the first ') + when;
}

function replacementAdvice(a, keys) {
  const name = a.display_name || a.name, n = keys.length;
  return `${n} sign-in${n === 1 ? '' : 's'} of ${name} can't be extended${urgentEnd(keys)}. `
    + `Whoever set ${name} up has to give it ${n === 1 ? 'a new one' : 'new ones'}.`;
}

function signInLabel(c, state = signInState(c), old = false) {
  const chip = (text, tone = 'plain') => h('span', { class: 'chip ' + tone,
    'data-in-use': state === 'in-use' ? c.id : null }, text);
  const dated = (label, join, value) => {
    const iso = isoOf(value);
    return chip(iso ? [label + join, calendarTime(iso)] : label);
  };
  switch (state) {
    case 'revoked': return dated('Revoked', ' ', c.revoked_at);
    case 'suspended': return chip('Suspended: an operator confirms it', 'warn');
    case 'ended': return dated('Ended', ' on ', endDate(c) === null ? null : c.expires_at);
    case 'in-use': {
      const iso = isoOf(c.last_used);
      const used = calendarTime(iso);
      used.textContent = Date.parse(iso) > Date.now() ? 'just now' : ago(iso);
      return chip(['In use (last used ', used, ')'], old ? 'warn' : 'ok');
    }
    case 'idle': return dated('Not used', ' since ', c.last_used);
    case 'never': return chip('Never used');
    default: return chip('Last use unknown', 'warn');
  }
}

const suspendedHeld = (c) => Boolean(c.suspended) && !c.revoked;
// The working credentials that allow something else than the agent's scopes. With scopes unknown: every
// working credential when they do not all allow the same.
export function otherCredentials(raw) {
  const working = credentialsOf(raw).filter(works);
  if (Array.isArray(raw.scopes)) return working.filter((c) => !sameScopes(c.scopes, raw.scopes));
  return working.some((c) => !sameScopes(c.scopes, working[0].scopes)) ? working : [];
}
// The card's line. It says what is so and blames nobody: an account may have narrowed its agent on
// purpose and left the older credential working.
export function scopesLine(raw) {
  if (raw.scopes === undefined && raw.scopes_source === undefined) return null;         // a service that does not say
  const known = Array.isArray(raw.scopes);
  const other = otherCredentials(raw).length;
  return h('div', { class: 'small', 'data-scopes': known ? raw.scopes.join(' ') : 'unknown', 'data-scopes-source': raw.scopes_source || '' },
    known ? ['May: ', scopeNames(raw.scopes), raw.scopes_source === 'inferred' ? ' (inferred from working credentials, not confirmed: revocation or expiry may have left an unintended credential working; its own account should check these)' : null, '.'] :
      'Nothing says what this agent may do. Choose under “What it may do” on the Agents page before it gets a new secret.',
    other ? h('div', { class: 'banner', role: 'status', 'data-scopes-differ': String(other) },
      known ? `${other} working ${other === 1 ? 'credential allows' : 'credentials allow'} something else than that.` : 'Its working credentials do not all allow the same.',
      ' “What it may do” on the Agents page shows each one and can revoke it.') : null);
}

// kittrial-5bb.456 item 7: every working credential is findable from the agent's row. The list with each
// Revoke is under "What it may do", which opens by itself when more than one works.
export function credentialCountLine(raw) {
  const working = credentialsOf(raw).filter(works).length;
  if (!working || raw.enabled === false) return null;
  return h('div', { class: 'small', 'data-credential-count': String(working) },
    working === 1 ? '1 working credential.' : `${working} working credentials: each is listed under “What it may do” below, with its Revoke.`);
}

// One agent's card: status, what is waiting, and exactly where to go to resume it.
// Slice 5 (kittrial-5bb.427, design 2.5): the card leads with the next step, read
// from the server's attention summary, and who acts on it; nothing is decided
// here. The compact row on My work keeps DIV[data-agent] with the name as its
// first H3 (pinned); only the lead line is added.
function resumeBlock(agent, folder, compact) {
  // A folder the server says is hidden from this reader has no row at all: "Not recorded" would be untrue.
  return h('div', { class: 'resume' },
    agent.working_directory_hidden === true ? null : h('div', { class: 'resume-row' },
      h('span', { class: 'resume-label' }, 'Folder'),
      folder ? h('code', { class: 'path', title: 'Open this folder in VS Code' }, folder) : h('span', { class: 'muted small' }, 'Not recorded'),
      folder ? h('button', { type: 'button', class: 'ghost', onclick: () => copy(folder, 'Folder path') }, 'Copy') : null),
    compact ? null : h('div', { class: 'resume-row' },
      h('span', { class: 'resume-label' }, 'Resume prompt (after setup)'),
      h('span', { class: 'small prompt' }, resumePrompt(agent)),
      h('button', { type: 'button', class: 'ghost', 'aria-label': 'Copy the resume prompt', onclick: () => copy(resumePrompt(agent), 'Resume prompt') }, 'Copy')),
    compact ? null : h('p', { class: 'small muted resume-hint' }, 'Needs .orchestra/agent.json in the folder; use Set up folder first.'));
}
const createdByNote = (raw) => (raw.created_by && raw.created_by !== raw.owner ? h('p', { class: 'small muted', 'data-created-by': raw.created_by },
  'Created by ', raw.created_by_display_name || raw.created_by, '. That superuser saw the first secret. Issue a new secret if this matters to you.') : null);
const projectsLine = (agent) => h('div', { class: 'small muted' }, 'Projects: ', agent.projects.map((p) => `${p.name} (${p.role})`).join(', ') || 'none');
const presentText = (value) => (typeof value === 'string' && value.trim() ? value.trim() : '');
// Keep stored text unchanged; make control, bidi and invisible format characters explicit in reading views
// (same [U+XXXX] pattern as requirement_baselines.js / owner_requirements.js, preventing U+2069 from closing <bdi>).
const CONTROL_OR_BIDI = /[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]/g;
const FORBIDDEN_INPUT_CHAR = /[\u0000-\u001f\u007f-\u00a0\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]/;
const codeTag = (c) => `U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}`;
const shownText = (text) => text.replace(CONTROL_OR_BIDI, (c) => `[${codeTag(c)}]`);
function forbiddenCharMessage(label, value) {
  const m = FORBIDDEN_INPUT_CHAR.exec(value);
  if (!m) return '';
  const ch = m[0];
  const named = ch === '\t' ? `a tab (${codeTag(ch)})`
    : ch === '\u00a0' ? `a non-breaking space (${codeTag(ch)})`
    : `character ${codeTag(ch)}`;
  return `${label} cannot contain ${named}.`;
}
// Owner-only: the server sends machine and notes to the owner (http_auth.py agent_view).
// Plain escaped text inside <bdi> (never HTML); an empty field shows nothing.
export function machineNotesLine(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const machine = presentText(raw.machine);
  const notes = presentText(raw.notes);
  if (!machine && !notes) return null;
  const parts = [];
  if (machine) parts.push('Machine: ', h('bdi', null, shownText(machine)));
  if (machine && notes) parts.push(' · ');
  if (notes) parts.push('Notes: ', h('bdi', null, shownText(notes)));
  return h('div', { class: 'small muted', 'data-machine-notes': raw.id || '' }, ...parts);
}

// What the My agents page keeps behind "Details" for each agent (kittrial-5bb.456 item 1): the parts of
// the full card that the one-line row leaves out.
export function agentCardMore(ctx, raw) {
  const agent = normalize(ctx, raw);
  return [resumeBlock(agent, agent.working_directory, false), createdByNote(raw), scopesLine(raw), projectsLine(agent),
    ownedBy(ctx, raw) ? machineNotesLine(raw) : null];
}

export function agentCard(ctx, raw, { compact = false, lean = false } = {}) {
  const agent = normalize(ctx, raw);
  const folder = agent.working_directory;
  // The next step is the server's own words (attention.summary); the actor is the
  // owner whenever the server says feedback/idle, else the agent.
  const needsOwner = ['feedback', 'idle'].includes(agent.attention);
  const nextText = agent.items && agent.items.length ? agent.items[0].text
    : agent.summary ? agent.summary
    : agent.attention === 'idle' ? `${agent.claimable} unclaimed task(s) in its projects.` : null;
  const next = nextText ? h('p', { class: 'next' }, 'Next: ', nextText, ' ',
    needsOwner ? h('span', { class: 'who-acts you' }, 'you') : null) : null;
  // Review r2 (notes item): the Next line says it once — the item list below is
  // the rest, never the same sentence again. Mock-up agents.html:35/46 keeps a
  // bare "nothing from you" Next with no chip on the agent case.
  const rest = agent.items && agent.items.length ? agent.items.slice(1) : [];
  const expiring = credentialsOf(raw).filter((credential) => credential.expires_soon && works(credential));
  const blocked = expiring.filter(c => !canExtendScope(c));
  const warning = expiring.find((credential) => credential.expiry_warning === 'urgent') || expiring[0];
  return h('article', { class: 'agent-card' + (agent.attention === 'feedback' ? ' needs' : '') },
    h('div', { class: 'agent-head' },
      h('div', null, h('h3', null, agent.display_name), h('div', { class: 'small muted' }, agent.tool || 'Agent', agent.last_seen_at ? [' · last active ', time(agent.last_seen_at)] : ' · not connected yet'),
        h('div', { class: 'small muted', 'data-agent-owner': ownerId(raw) || '', 'data-agent-id': raw.id || agent.id || '' }, ownerLine(raw))),
      attentionChip(agent.attention)),
    raw && raw.wake && raw.wake.wake_state === 'not-awake'
      ? h('div', { class: 'banner crit', role: 'status' },
          'Not awake: ', raw.wake.wake_reason || 'unknown',
          raw.wake.not_awake_since ? [' (since ', time(raw.wake.not_awake_since), ')'] : '')
      : null,
    next,
    rest.length ? h('ul', { class: 'agent-items' }, rest.map((i) => h('li', null,
      h('a', { href: ctx.href(`/p/${i.project_id}/t/${i.task_id}`) }, i.title), h('span', { class: 'small muted' }, ' — ', i.text)))) :
      agent.items && agent.items.length ? null :
      agent.summary && nextText !== agent.summary ? h('p', { class: 'small muted' }, agent.summary) :
      agent.attention === 'idle' && !nextText ? h('p', { class: 'small muted' }, `${agent.claimable} unclaimed task(s) in its projects.`) : null,
    lean ? null : resumeBlock(agent, folder, compact),
    lean ? null : createdByNote(raw),
    manages(ctx, raw) ? disableNotDeleteHint(raw) : null,
    warning ? h('div', { class: 'banner ' + (warning.expiry_warning === 'urgent' ? 'crit' : 'warn'), role: 'status' },
      `A credential expires within ${expiryWindow(warning)}.`,
      manages(ctx, raw) && raw.enabled !== false ? [
        blocked.length ? ' ' + replacementAdvice(raw, blocked) : null,
        !blocked.length ? ' Extend it under What it may do to keep the existing secret working.' :
          expiring.length > blocked.length ? ` The ${expiring.length - blocked.length === 1 ? 'other one' : 'others'} can be extended under What it may do.` : null,
      ] : null) : null,
    compact || lean ? null : scopesLine(raw),
    compact ? null : credentialCountLine(raw),
    manages(ctx, raw) ? h('div', { class: 'copy-row' },
      h('button', { type: 'button', 'aria-label': 'Set up the folder for ' + agent.display_name, onclick: (event) => reopenSetup(ctx, raw.id, event.currentTarget) }, 'Set up folder')) : null,
    compact || lean ? null : projectsLine(agent));
}

// Only shown on an agent that has acted: it says deletion loses history, so prefer
// disabling. An agent that never called in (no last_seen_at) gets no hint.
export function disableNotDeleteHint(raw) {
  return hasActed(raw) ? h('p', { class: 'small muted', 'data-disable-not-delete': raw.id || '' },
    'Its contributions and reviews stay attributed to it; disable it instead of deleting it.') : null;
}

// A same-spelling, case-insensitive match among the LOADED agents (kittrial-5bb.561):
// cross-owner reuse stays allowed, so it only warns (with the owner named) plus a
// confirm — never refuses. The server's own 409 (secret-file clash) stays the backstop.
export function duplicateNamed(agents, name) {
  const clean = String(name || '').trim().toLowerCase();
  if (!clean) return null;
  return (agents || []).find((a) => String(a.name || '').toLowerCase() === clean) || null;
}

export function duplicateWarning(dup) {
  const who = dup.owner_display_name || ownerId(dup) || 'another account';
  const id = dup.id ? ` (${dup.id})` : '';
  return `“${dup.name}” is already used by ${who}${id}. Reusing the name is allowed, but creates confusion in reviews and attribution. Create “${dup.name}” anyway?`;
}

// Open by itself when the agent has something the owner must see: more than one working credential
// (each with its Revoke), one about to expire, scopes that differ, unknown or inferred scopes, or a creator other than the owner
// (their notes live inside Details and must not be hidden).
const needsDetails = (raw) => credentialsOf(raw).filter(works).length > 1
  || credentialsOf(raw).some((c) => c.expires_soon && works(c)) || otherCredentials(raw).length > 0
  || raw.scopes === null || raw.scopes_source === 'inferred' || Boolean(raw.created_by && raw.created_by !== raw.owner);

// The owner's score line (kittrial-5bb.650.4 Slice 2): one lane row of GET /v1/scores in a few words.
// Only the server's numbers: rounds average, approvals, held claims out of assessed claims (or
// `unassessed` when nothing was assessed, never a held claim by default) and the lane's own stalls.
export function laneScoreWords(row, days = 30) {
  if (!row || typeof row !== 'object') return null;
  const rounds = row.rounds || {};
  const honest = row.honest_totals || {};
  const stalls = row.stalls || {};
  const held = Number(honest.claims_held) || 0;
  const missed = Number(honest.claims_did_not_match) || 0;
  const claims = (held + missed) > 0 ? `${held}/${held + missed}` : 'unassessed';
  const avg = rounds.mean_rounds;
  return `Score (${days}d): rounds avg ${avg === null || avg === undefined ? '—' : avg} · ${Number(rounds.tasks_approved) || 0} approved · `
    + `honest ${claims} · ${Number(stalls.own_move_stalls_total) || 0} own-move stalls`;
}

// One cross-project scores answer as a Map from a lane's actor to its row; anything else is an empty Map.
export function scoreRows(report) {
  if (!report || typeof report !== 'object' || !Array.isArray(report.by_lane)) return new Map();
  return new Map(report.by_lane.filter((row) => row && typeof row.actor === 'string').map((row) => [row.actor, row]));
}

// kittrial-5bb.597: what the agent holds, as numbers only, from the read already made (attention.counts, the top-level
// truncation keys and claim_limit). No task id or title: the server keeps those out of this read on purpose.
const CLAIM_COUNTS = [['claimed', 'claimed'], ['in_progress', 'in progress'], ['blocked', 'blocked'], ['changes_requested', 'with changes requested'],
  ['awaiting_review', 'waiting for review'], ['awaiting_integration', 'waiting for integration'], ['comment_attention', 'with new comments'], ['claimable', 'it could claim']];
function claimsBlock(raw) {
  const attention = raw.attention && typeof raw.attention === 'object' ? raw.attention : {};
  const counts = attention.counts && typeof attention.counts === 'object' ? attention.counts : null;
  const ownShort = attention.own_tasks_truncated === true, snapshotShort = attention.snapshot_truncated === true;
  const lines = CLAIM_COUNTS.filter(([key]) => counts && Number(counts[key]) > 0).map(([key, words]) => h('li', { 'data-claim-count': key },
    `${(key === 'claimable' ? snapshotShort : ownShort) ? 'at least ' : ''}${Number(counts[key])} ${words}`));
  const limit = raw.claim_limit;
  return h('section', { class: 'agent-claims', 'data-panel-claims': raw.id || '', 'aria-label': 'Work and claims' },
    h('h3', { class: 'small' }, 'Work and claims'),
    lines.length ? h('ul', { class: 'agent-claim-counts' }, lines)
      : h('p', { class: 'small muted', 'data-claims-none': '' }, counts && attention.state !== 'not-computed' && !ownShort && !snapshotShort ? 'Nothing claimed or in progress.' : 'No counts to show.'),
    limit === null || limit === undefined ? null : h('p', { class: 'small muted', 'data-claim-limit': String(limit) }, `May hold ${limit} undelivered ${Number(limit) === 1 ? 'claim' : 'claims'} at once.`),
    ownShort || snapshotShort ? h('p', { class: 'small muted', 'data-claims-truncated': '' }, 'Not all of its work was read, so there may be more than this.') : null);
}

// kittrial-5bb.597: Escape closes the side panel from anywhere on the page. One listener on the document at most: the
// next list() takes the last one off, and one whose view is no longer current takes itself off.
let agentsKeydown = null;
function dropAgentsKeydown() {
  if (agentsKeydown && typeof document.removeEventListener === 'function') document.removeEventListener('keydown', agentsKeydown);
  agentsKeydown = null;
}
// A modal dialog (a confirmation, the set-up wizard) takes Escape for itself.
function dialogOpen() {
  const found = document.body && typeof document.body.querySelectorAll === 'function' ? Array.from(document.body.querySelectorAll('dialog')) : [];
  return found.some((d) => d.open === true || d.getAttribute('open') !== null);
}
const INTERACTIVE = new Set(['A', 'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'LABEL', 'SUMMARY']);
function insideControl(target, row) {
  // The cell round the tick box counts as the box: a click just beside it is a missed tick, not a wish to open the row.
  for (let node = target; node && node !== row; node = node.parentNode) if (INTERACTIVE.has(node.tagName) || node.className === 'col-select') return true;
  return false;
}
function textSelected() {
  try { return typeof window.getSelection === 'function' && String(window.getSelection() || '') !== ''; } catch { return false; }
}

export async function list(ctx) {
  dropAgentsKeydown();
  // The page's structure is there at once, in its final order; the agents and the accounts fill in
  // their own places (kittrial-5bb.456 item 1), so nothing below them is pushed down later.
  const host = h('div', { class: 'stack', 'data-agents-host': '', 'aria-busy': 'true' },
    // The skeleton in the agents' own place (kittrial-5bb.525 slice e): it says so to a screen
    // reader, and the cards replace it where it stands (kittrial-5bb.456 item 1).
    h('div', { class: 'panel', 'data-agents-loading': '' }, h('div', { class: 'panel-body' }, loading('Loading your agents…'))));
  let unconfirmedOnly = false;
  let cursor = null;
  // kittrial-5bb.522 slice 3: the filters live in the page's query (ctx.setQuery, slice 1's mechanism), so a
  // filtered list survives a reload and Back; the Owner choice extends the old Mine/All (default All since
  // kittrial-5bb.636).
  const view = typeof ctx.currentView === 'function' ? ctx.currentView() : null;
  const remembered = typeof ctx.rememberedProject === 'function' ? ctx.rememberedProject() : null;
  const projectById = (pid) => (ctx.projects || []).find((p) => p.id === pid) || null;
  let f = readAgentFilters(ctx.query, { remembered, held: (ctx.projects || []).map((p) => p.id) });
  const projectRows = new Map();
  let filtersEl = null;
  const queried = (key) => (ctx.query && typeof ctx.query.get === 'function' && ctx.query.get(key)) || '';
  let searchText = queried('q');
  let searchTimer = null;
  let lastData = null;
  const previous = [];
  const pendingReleases = new Map();
  // .596 decides Mine/All from the server's multiple_owners; the Owner select (.522 s3) names the owners of the
  // pages read so far. No probe and no extra request (the .596 r2 + .522 s3 resolution, kittrial-5bb.596).
  const loaded = { items: [], owners: [], multipleOwners: false };
  function mineFilter(items) {
    return h('div', { class: 'copy-row', role: 'group', 'aria-label': 'Whose agents to show', 'data-mine-filter': '' },
      mineButton('Mine', f.owner === 'mine'), mineButton('All', f.owner === ALL), otherOwnerChoice());
  }
  function mineButton(label, active) {
    const value = label === 'Mine' ? 'mine' : ALL;
    return h('button', { type: 'button', class: active ? 'primary' : 'ghost', 'aria-pressed': String(Boolean(active)),
      'data-mine-choice': label, onclick: () => setFilters({ owner: value }) }, label);
  }
  // One owner's agents: every owner the caller may see, across pages (loaded.owners), named as the server names them.
  function ownerNameOf(uid) {
    const row = loaded.items.find((a) => ownerId(a) === uid) || [...projectRows.values()].flatMap((r) => r.items || []).find((a) => ownerId(a) === uid);
    return (row && (row.owner_display_name || row.owner_name)) || uid;
  }
  function otherOwnerChoice() {
    const others = loaded.owners.filter((uid) => !(ctx.me && uid === ctx.me.id));
    if (!others.length) return null;
    const one = f.owner !== 'mine' && f.owner !== ALL;
    return h('select', { 'aria-label': 'Agents of one owner', 'data-agent-filter': 'owner', onchange: (event) => setFilters({ owner: event.target.value || ALL }) },
      h('option', { value: '', selected: one ? null : true }, 'One owner…'),
      others.map((uid) => h('option', { value: uid, selected: f.owner === uid ? true : null }, ownerNameOf(uid))));
  }
  // kittrial-5bb.597: filters, search, sort and the open agent go into the URL together, in one write. A search still
  // waiting for its pause goes with it.
  function syncQuery() {
    clearTimeout(searchTimer);
    searchTimer = null;
    if (typeof ctx.setQuery === 'function') ctx.setQuery(agentsPageQuery({ filters: agentFilterQuery(f, { remembered }), search: searchText, sort, agent: panelId || pendingAgent }), view);
  }
  function clearSearch() { searchText = ''; searchInput.value = ''; }
  // A filter changes the view, never a read: the rows already loaded are drawn again. The project's own agents are
  // read once per chosen project, and only for a project the viewer owns.
  function setFilters(next) {
    f = { ...f, ...next };
    syncQuery();
    if (lastData) renderLoaded(lastData);
    readProjectRows();
  }
  function readProjectRows() {
    const pid = f.project;
    if (pid === ALL || projectRows.has(pid) || !ownsProject(projectById(pid))) return;
    projectRows.set(pid, { items: null, failed: false });
    ctx.api.projectAgents(pid).then((data) => {
      projectRows.set(pid, { items: (data && Array.isArray(data.items)) ? data.items : [], failed: false });
    }, () => { projectRows.set(pid, { items: [], failed: true }); }).then(() => { if (lastData && f.project === pid) renderLoaded(lastData); });
  }
  function filtersRow() {
    const pids = [...new Set(loaded.items.flatMap(projectIdsOf).concat(f.project !== ALL ? [f.project] : []))];
    // J3: the choices are what the loaded agents have (and the one chosen, so a reload never loses it).
    const kinds = [...new Set(loaded.items.map(kindOf).concat(f.kind !== ALL ? [f.kind] : []))].sort((x, y) => x.localeCompare(y));
    const statuses = STATUSES.filter((s) => s === f.status || loaded.items.some((a) => statusMatches(a, s)));
    const name = (pid) => (projectById(pid) || {}).name || pid;
    const chosen = f.project !== ALL ? projectById(f.project) : null;
    const select = (key, label, options, value) => h('label', { class: 'filter-choice' }, h('span', { class: 'small muted' }, label),
      h('select', { 'data-agent-filter': key, onchange: (event) => setFilters({ [key]: event.target.value }) },
        options.map(([v, text]) => h('option', { value: v, selected: v === value ? true : null }, text))));
    filtersEl = h('div', { class: 'filters', 'data-agent-filters': '' },
      select('project', 'Project', [[ALL, 'Every project'], ...pids.map((pid) => [pid, name(pid)])], f.project),
      f.project !== ALL ? select('role', 'Role here', [[ALL, 'Any'], ['coordinator', 'Coordinator grant'], ['member', 'Member without a grant']], f.role) : null,
      select('online', 'Online', [[ALL, 'Any'], ['online', `Seen in the last ${ONLINE_MINUTES} minutes`], ['quiet', 'Not seen recently']], f.online),
      select('kind', 'Runs in', [[ALL, 'Any'], ...kinds.map((k) => [k, k])], f.kind),
      select('status', 'Status', [[ALL, 'Any'], ...statuses.map((s) => [s, statusLabel(s)])], f.status),
      chosen && !chosen.archived ? h('label', { class: 'check' }, h('input', { type: 'checkbox', 'data-agent-filter': 'notin', checked: f.notin ? true : null,
        onchange: (event) => setFilters({ notin: event.target.checked }) }), `Include my agents not in ${chosen.name || f.project}`) : null);
    return filtersEl;
  }
  function showingLine(ownerShown) {
    const parts = showingParts(f, { me: ctx.me, ownerShown, projectName: (pid) => (projectById(pid) || {}).name || pid, ownerName: ownerNameOf });
    if (!parts.length) return null;
    return h('p', { class: 'small', 'data-showing': '' }, 'Showing: ', parts.join(' · '), ' · ',
      h('button', { type: 'button', class: 'link', 'data-action': 'change-filters', onclick: () => {
        const first = filtersEl && filtersEl.querySelector('select');
        if (first && typeof first.focus === 'function') first.focus();
      } }, 'change'), ' · ',
      h('button', { type: 'button', class: 'link', 'data-action': 'show-all', onclick: () => { clearSearch(); setFilters({ owner: ALL, project: ALL, role: ALL, online: ALL, notin: false, kind: ALL, status: ALL }); } }, 'show all'));
  }
  const inLine = (a) => {
    const role = roleIn(a, f.project);
    const pname = (projectById(f.project) || {}).name || f.project;
    return role ? h('div', { class: 'small', 'data-in-project': role }, `In ${pname}: `, role === 'coordinator' ? 'coordinator (grant)' : 'member, no coordinator grant') : null;
  };
  // Other people's agents in a project the viewer owns: read-only here; their grants are given on the project's Agents.
  function projectOnlyPanel() {
    const entry = projectRows.get(f.project);
    if (!entry) return null;
    const pname = (projectById(f.project) || {}).name || f.project;
    if (entry.failed) return h('p', { class: 'small muted', 'data-panel': 'agents-in-project', 'data-failed': 'true' }, `The agents of other people in ${pname} could not be read.`);
    const rows = projectOnlyRows(entry.items || [], new Set(loaded.items.map((a) => a.id)), f, { me: ctx.me });
    if (!rows.length) return null;
    return h('section', { class: 'panel', 'data-panel': 'agents-in-project' },
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, `Other people’s agents in ${pname} `, h('span', { class: 'nav-count' }, rows.length)),
        h('span', { class: 'small muted' }, 'Read-only here: their grants are given on the project’s Agents.')),
      h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Agent'), h('th', { scope: 'col' }, 'Owner'), h('th', { scope: 'col' }, `In ${pname}`), h('th', { scope: 'col' }, 'Last seen'))),
        h('tbody', null, rows.map((a) => h('tr', { 'data-project-agent': a.id },
          h('td', null, a.name), h('td', null, a.owner_display_name || 'its owner'),
          h('td', null, roleIn(a, f.project, { inProject: true }) === 'coordinator' ? 'coordinator (grant)' : 'member, no coordinator grant'),
          h('td', null, a.last_seen_at ? time(a.last_seen_at) : 'not seen recently')))))));
  }
  // "Include my agents not in <project>": only the viewer's own agents get "Add to <project>" (PATCH /v1/agents/{aid});
  // another person's loaded agent (a superuser's list) only says whom to ask.
  function notInPanel() {
    if (f.project === ALL || !f.notin) return null;
    const chosen = projectById(f.project);
    if (!chosen || chosen.archived) return null;
    const pname = chosen.name || f.project;
    const outside = loaded.items.filter((a) => !roleIn(a, f.project));
    const mine = outside.filter((a) => ownedBy(ctx, a));
    const theirs = outside.filter((a) => !ownedBy(ctx, a));
    return h('section', { class: 'panel', 'data-panel': 'agents-not-in-project' },
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, `Your agents not in ${pname}`)),
      h('div', { class: 'panel-body stack' },
        mine.length ? h('ul', { class: 'open-items' }, mine.map((a) => h('li', { 'data-not-in': a.id }, a.display_name || a.name, ' ',
          h('button', { type: 'button', 'data-action': 'add-to-project', onclick: async (event) => {
            const done = await act(event.currentTarget, () => addToProject(ctx, a, f.project), { success: `${a.display_name || a.name} added to ${pname}` }).catch(() => null);
            if (done) load();
          } }, `Add to ${pname}`)))) : h('p', { class: 'small muted' }, `Every agent of yours already works in ${pname}.`),
        theirs.length ? h('ul', { class: 'open-items' }, theirs.map((a) => h('li', { 'data-ask': a.id },
          `Ask ${a.owner_display_name || a.owner_name || 'its owner'} to add ${a.display_name || a.name} to this project from Agents.`))) : null));
  }
  function visibleItems() {
    // Mine is a caller-level view, not a page-level one (kittrial-5bb.561 r2): an audit view
    // (superuser + inferred/unknown-scopes box ticked) shows every loaded row, and Mine
    // itself is stable across pages (decided from all owners the caller may see, not the page).
    const audit = Boolean(unconfirmedOnly && ctx.me && ctx.me.superuser);
    const base = filterAgents(loaded.items, f, { me: ctx.me, ownerShown: !audit && mineShown() });
    if (!searchText.trim()) return base;
    return base.filter((a) => searchMatch(a, searchText));
  }
  // kittrial-5bb.630 (C8): the search matches name, owner and machine, the machine only on rows that show it.
  function searchMatch(a, text) {
    return matchesEntityFilter(text, {
      names: [a.display_name, a.name, a.owner_display_name, a.owner_name, ownedBy(ctx, a) ? presentText(a.machine) : null],
      ids: [a.id, ownerId(a)],
    });
  }
  function mineShown() {
    return Boolean(ctx.me && loaded.items.length && (ctx.me.superuser || loaded.multipleOwners));
  }
  // The header (kittrial-5bb.525 slice b): the key is the server's total of the agents this list
  // reads (data.total), filled when the read returns; the next action takes the reader to the
  // "Add an agent" form further down this page.
  // kittrial-5bb.522 slice 3, condition 4: the server's own sentences (claim limits, prompts, the hand-over
  // walkthrough, approval reasons) still send people to "My agents"; the lede keeps that name findable.
  const head = pageHead({ title: 'Agents', lede: 'One line per agent: see which has something to do, then open its folder and start it. Nothing checks in automatically. This page was called My agents.',
    key: 'pending', actions: h('button', { type: 'button', class: 'primary', 'data-next-action': 'add-agent', onclick: () => {
      const input = document.getElementById('a-name');
      if (!input) return;
      input.scrollIntoView({ block: 'center' });
      input.focus({ preventScroll: true });
    } }, 'Add an agent') });
  const searchInput = h('input', {
    type: 'search',
    placeholder: 'Filter agents by name, account, or ID',
    'aria-label': 'Filter agents',
    'data-filter': 'agents',
  });
  if (searchText) searchInput.value = searchText;
  searchInput.addEventListener('input', () => {
    searchText = searchInput.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(syncQuery, SEARCH_QUERY_MS);
    if (lastData) renderLoaded(lastData);
  });
  const filter = h('div', { class: 'stack' },
    h('div', { class: 'filters' }, searchInput),
    ctx.me && ctx.me.superuser ? h('label', { class: 'check' },
      h('input', { type: 'checkbox', 'data-filter': 'unconfirmed-scopes', onchange: (event) => {
      showReport(null);
      unconfirmedOnly = event.target.checked;
      cursor = null;
      previous.length = 0;
      load();
    } }), 'Show agents with inferred or unknown scopes') : null);
  // kittrial-5bb.630: one table of every agent the caller may read (the whole list, by the same paged route).
  // Sorting, search and the filters work on the loaded rows. An agent's details open in one side panel (J2): the
  // table is not rebuilt and no row grows, so the list keeps its place; closing puts the scroll and the focus back.
  // The panel is built on open and its history is read then (cached for the page's life). A row that needs
  // attention is marked, and nothing opens by itself. Bulk actions go one key at a time through the existing extend
  // and revoke routes.
  let panelId = null;
  let pendingAgent = queried('agent') || null;   // the URL's agent, until the first read says whether it is in the list
  let panelFor = null;
  let panelScroll = 0;
  let panelClose = null;
  let panelHidden = null;                         // the panel's "Hidden by current filter" line
  let shownIds = new Set();
  let tableWrap = null;
  const panelHost = h('div', { 'data-agent-panel-host': '', hidden: true });
  const rowParts = new Map();
  const historyCache = new Map();
  const selected = new Set();
  let sort = readAgentSort(ctx.query);
  // Keep the live region and the last report mounted while filters and rows change.
  const controls = h('div', { class: 'stack' });
  const reportHost = h('div', { hidden: true });
  const ending = h('div', { role: 'status', hidden: true });
  const buttons = h('div', { class: 'copy-row', 'data-bulk': '' });
  const actions = h('div', { class: 'copy-row', hidden: true }, buttons);
  const tableArea = h('div', { class: 'stack' });
  function mount() {
    if (controls.parentNode !== host) host.replaceChildren(controls, reportHost, ending, actions, tableArea, panelHost);
  }
  // The "Extend" batch on its way: its progress line, which every redraw puts back, while both controls stay disabled.
  // `extended` holds the ids of the keys it has extended: until a read begun after the batch arrives, the rows still
  // say "expires soon", and none of these keys is sent a second time.
  let extending = false, checkingOld = false;
  const extended = new Set();
  const SORT_COLUMNS = [['name', 'Name'], ['owner', 'Owner'], ['projects', 'Projects / role'], ['machine', 'Machine'],
    ['seen', 'Last seen'], ['expires', 'Expires'], ['keys', 'Keys'], ['state', 'State']];
  const keysManaged = (a) => manages(ctx, a);
  const historyOf = (aid) => {
    if (!historyCache.has(aid)) historyCache.set(aid, ctx.api.agentHistory(aid).catch((error) => { historyCache.delete(aid); throw error; }));
    return historyCache.get(aid);
  };
  function hiddenReasons(shown) {
    // Each active narrowing, with how many rows it alone hides, and its one-click clear.
    const audit = Boolean(unconfirmedOnly && ctx.me && ctx.me.superuser);
    const ownerShown = !audit && mineShown();
    const count = (g, text) => {
      const base = filterAgents(loaded.items, g, { me: ctx.me, ownerShown });
      return (text.trim() ? base.filter((a) => searchMatch(a, text)) : base).length;
    };
    const out = [];
    const reason = (label, without, clear) => { const n = count(without.f, without.text) - shown.length; if (n > 0) out.push({ label, n, clear }); };
    if (ownerShown && f.owner !== ALL) reason(`the Owner filter (${f.owner === 'mine' ? 'Mine' : ownerNameOf(f.owner)})`, { f: { ...f, owner: ALL }, text: searchText }, () => setFilters({ owner: ALL }));
    if (f.project !== ALL) reason(`the Project filter (${(projectById(f.project) || {}).name || f.project})`, { f: { ...f, project: ALL, role: ALL }, text: searchText }, () => setFilters({ project: ALL, role: ALL }));
    if (f.project !== ALL && f.role !== ALL) reason('the Role filter', { f: { ...f, role: ALL }, text: searchText }, () => setFilters({ role: ALL }));
    if (f.online !== ALL) reason('the Online filter', { f: { ...f, online: ALL }, text: searchText }, () => setFilters({ online: ALL }));
    if (f.kind !== ALL) reason(`the Runs in filter (${f.kind})`, { f: { ...f, kind: ALL }, text: searchText }, () => setFilters({ kind: ALL }));
    if (f.status !== ALL) reason(`the Status filter (${statusLabel(f.status)})`, { f: { ...f, status: ALL }, text: searchText }, () => setFilters({ status: ALL }));
    if (searchText.trim()) reason('the search', { f, text: '' }, () => { clearSearch(); syncQuery(); if (lastData) renderLoaded(lastData); });
    return out;
  }
  function countLine(data, shown, where) {
    const total = loaded.items.length;
    const reasons = hiddenReasons(shown);
    const parts = [h('span', { class: 'small', 'data-agent-count': where },
      shown.length === total ? `${total} ${total === 1 ? 'agent' : 'agents'}` : `${shown.length} of ${total} agents shown`)];
    for (const r of reasons) parts.push(h('span', { class: 'small muted', 'data-hidden-by': r.label }, ` · ${r.n} hidden by ${r.label} · `),
      h('button', { type: 'button', class: 'link', 'data-action': 'clear-narrowing', onclick: r.clear }, 'Show all'));
    if (data.clipped) parts.push(h('span', { class: 'small muted', 'data-list-clipped': '' }, ` · only the first ${loaded.items.length} agents were read`));
    else if (data.short) parts.push(h('span', { class: 'small muted', 'data-list-short': '' }, ` · the server counted ${data.total}; reload to read the rest`));
    return h('div', { class: 'copy-row', 'data-agent-pages': where }, ...parts);
  }
  function accountNote() {
    if (!ctx.me || ctx.me.superuser) return null;
    const me = ctx.me.display_name || ctx.me.username || 'this account';
    return h('p', { class: 'small muted', 'data-account-note': '' }, `Only agents owned by ${me} are listed. Agents owned by another account appear when you sign in as that account; a site admin sees all agents.`);
  }
  function sortHeader(column, label) {
    const active = sort.column === column;
    return h('th', { scope: 'col', class: 'col-' + column, 'aria-sort': active ? sort.direction : 'none' },
      h('button', { type: 'button', class: 'link', 'data-sort': column, onclick: () => {
        sort = active ? { column, direction: sort.direction === 'ascending' ? 'descending' : 'ascending' } : { column, direction: 'ascending' };
        syncQuery();
        if (lastData) renderLoaded(lastData);
      } }, label));
  }
  function expiresCell(a) {
    const soonest = soonestExpiry(a);
    if (soonest === null) {
      const ended = latestEnd(a);
      return h('td', { class: 'col-expires', 'data-label': 'Expires' },
        ended === null ? '—' : ['ended ', calendarTime(new Date(ended).toISOString())]);
    }
    const expiring = credentialsOf(a).filter((c) => c.expires_soon && works(c));
    const urgent = expiring.some((c) => c.expiry_warning === 'urgent');
    return h('td', { class: 'col-expires', 'data-label': 'Expires' }, time(new Date(soonest).toISOString()),
      expiring.length ? [' ', h('span', { class: 'chip ' + (urgent ? 'crit' : 'warn'), 'data-expires-soon': a.id, 'data-expiry-warning': urgent ? 'urgent' : 'warning' }, urgent ? 'urgent' : 'soon')] : null);
  }
  function keysCell(a) {
    const working = credentialsOf(a).filter(works).length;
    const old = supersededKeys(a).length;
    return h('td', { class: 'col-keys', 'data-label': 'Keys' }, String(working), old ? h('span', { class: 'small muted', 'data-old-keys-count': a.id }, ` +${old} old`) : null);
  }
  function projectsCell(a) {
    if (f.project === ALL) {
      // Every project: each coordinator grant beside its project; with none, what the agent is (kittrial-5bb.597).
      const pids = projectIdsOf(a);
      const coordinates = pids.filter((pid) => roleIn(a, pid) === 'coordinator');
      const names = pids.map((pid) => ((projectById(pid) || {}).name || pid) + (coordinates.includes(pid) ? ' (coordinator)' : ''));
      return h('td', { class: 'col-projects', 'data-label': 'Projects' }, names.length ? names.join(', ') : '—',
        coordinates.length ? null : h('div', { class: 'small muted', 'data-agent-role': a.id }, a.role || 'worker'));
    }
    const names = projectIdsOf(a).map((pid) => (projectById(pid) || {}).name || pid);
    const role = roleIn(a, f.project);
    return h('td', { class: 'col-projects', 'data-label': 'Projects' }, names.length ? names.join(', ') : '—', role ? h('div', { class: 'small muted' }, role === 'coordinator' ? 'coordinator here' : 'member here') : null);
  }
  const needsAttention = (a) => needsDetails(a) || pendingReleases.has(a.id);
  const rowClass = (a) => [panelId === a.id ? 'open' : null, needsAttention(a) ? 'needs-attention' : null].filter(Boolean).join(' ') || null;
  function agentRow(a) {
    const open = panelId === a.id;
    const tick = keysManaged(a) ? h('input', { type: 'checkbox', 'aria-label': 'Select ' + (a.display_name || a.name), 'data-select': a.id,
      checked: selected.has(a.id) ? true : null, onchange: (event) => { if (event.target.checked) selected.add(a.id); else selected.delete(a.id); if (lastData) renderLoaded(lastData); } }) : null;
    const button = h('button', { type: 'button', class: 'link', 'aria-expanded': String(open), 'aria-controls': 'agent-panel', 'data-open-row': a.id,
      onclick: () => togglePanel(a.id) }, a.display_name || a.name);
    // An agent's lane is named by its actor (the agent's id): no actor string, no place to fill.
    const scorePlace = typeof a.actor === 'string' ? h('div', { class: 'small muted', 'data-agent-score': a.actor, hidden: true }) : null;
    const row = h('tr', { 'data-agent': a.id, class: rowClass(a), 'data-needs-attention': needsAttention(a) ? a.id : null,
      'aria-current': open ? 'true' : null,
      // The whole row opens the panel; its own controls, and a drag that selects text, keep their meaning.
      onclick: (event) => { if (!insideControl(event.target, row) && !textSelected()) togglePanel(a.id); } },
      h('td', { class: 'col-select' }, tick),
      h('td', { class: 'col-name' }, button, needsAttention(a) ? h('span', { class: 'visually-hidden' }, ' (needs attention)') : null,
        a.tool ? h('div', { class: 'small muted' }, a.tool) : null,
        // kittrial-5bb.650.4 Slice 2: the score line's place, filled after the rows are drawn, never awaited before them.
        scorePlace),
      h('td', { class: 'col-owner', 'data-label': 'Owner', title: ownerId(a) || '' }, a.owner_display_name || a.owner_name || ownerId(a) || '—'),
      projectsCell(a),
      h('td', { class: 'col-machine', 'data-label': 'Machine' }, ownedBy(ctx, a) && presentText(a.machine) ? h('bdi', null, shownText(presentText(a.machine))) : '—'),
      h('td', { class: 'col-seen', 'data-label': 'Last seen' }, a.last_seen_at ? time(a.last_seen_at) : 'never'),
      expiresCell(a), keysCell(a),
      h('td', { class: 'col-state', 'data-label': 'State' }, attentionChip(attentionOf(a)), a.enabled === false ? [' ', h('span', { class: 'chip' }, 'Disabled')] : null));
    rowParts.set(a.id, { row, button, agent: a, scorePlace, actor: typeof a.actor === 'string' ? a.actor : null });
    return row;
  }
  function oldKeysBlock(a) {
    const entries = supersededKeys(a);
    if (!entries.length) return null;
    // What the reader saw and ticked (codexrev M2): the batch is limited to it (revokeSelection).
    const shown = new Map(entries.map((e) => [e.credential.id, { checked: e.ticked, explicit: false, state: e.state, inUse: e.inUse, uncertain: e.uncertain }]));
    const line = (e) => h('li', { 'data-old-key': e.credential.id, 'data-old-kind': e.kind },
      keysManaged(a) ? h('input', { type: 'checkbox', 'aria-label': 'Revoke ' + e.credential.id, 'data-old-key-tick': e.credential.id, checked: e.ticked ? true : null,
        onchange: (event) => Object.assign(shown.get(e.credential.id), { checked: event.target.checked, explicit: true }) }) : null, ' ',
      signInLabel(e.credential, e.state, true), ' ', h('code', null, e.credential.id),
      e.kind === 'b' ? [' · created ', calendarTime(e.credential.created_at),
        ' · expires ', calendarTime(e.credential.expires_at)] : null);
    return h('details', { class: 'deliver', 'data-old-keys': a.id }, h('summary', null, `${entries.length} old ${entries.length === 1 ? 'key' : 'keys'}`),
      h('ul', { class: 'open-items' }, entries.map(line)),
      keysManaged(a) ? h('button', { type: 'button', 'data-action': 'revoke-old-keys', onclick: async (event) => {
        if (checkingOld || extending) return;
        checkingOld = event.target.disabled = true;
        try { await revokeOld(a, shown, event.target); }
        finally { checkingOld = false; syncKeyButtons(); }
      } }, 'Revoke old keys') : null);
  }
  function panel(a) {
    // Built only when it opens: the cost of the page does not grow with every agent's details. Every open is the
    // reader's, so the history is read at once (and kept for the page's life).
    const name = a.display_name || a.name;
    const history = manages(ctx, a) ? historyPanel(() => historyOf(a.id), { open: true }) : null;
    return h('aside', { class: 'agent-panel', id: 'agent-panel', role: 'region', 'aria-label': `Details of ${name}`, 'data-agent-panel': a.id,
      onkeydown: (event) => { if (event.key === 'Escape' && !event.defaultPrevented && !event.isComposing && !dialogOpen()) { if (typeof event.preventDefault === 'function') event.preventDefault(); closePanel(); } } },
      h('div', { class: 'agent-panel-head' }, h('h2', { class: 'small' }, name),
        panelClose = h('button', { type: 'button', class: 'ghost', 'data-action': 'close-panel', 'aria-label': `Close the details of ${name}`, onclick: () => closePanel() }, 'Close')),
      panelHidden = h('p', { class: 'small muted', role: 'status', 'data-hidden-by-filter': '', hidden: shownIds.has(a.id) }, 'Hidden by current filter'),
      h('div', { class: 'stack', 'data-agent': a.id }, agentCard(ctx, a, { lean: true }),
        claimsBlock(a),
        f.project !== ALL ? inLine(a) : null,
        // Machine and Keys are always here; below 640 px they are only here (the table hides those columns).
        h('p', { class: 'small muted', 'data-panel-machine-keys': a.id },
          `Machine: ${ownedBy(ctx, a) && presentText(a.machine) ? shownText(presentText(a.machine)) : '—'} · Keys: ${credentialsOf(a).filter(works).length}`),
        oldKeysBlock(a),
        h('details', { class: 'agent-details', 'data-agent-details': a.id, open: true },
          h('summary', null, 'Details and settings'),
          h('div', { class: 'stack' }, ...agentCardMore(ctx, a), manages(ctx, a) ? editClaimLimit(a) : null, manages(ctx, a) ? editFolder(a) : null, manages(ctx, a) ? editProjects(a) : null, manages(ctx, a) ? editScopes(a) : null,
            ownedBy(ctx, a) ? disableAndReleaseBlock(a) : null, history))));
  }
  // The panel is drawn again only when it shows another agent or a fresh read of this one, so a tick or a sort
  // does not throw away what is being typed in it.
  function renderPanel() {
    const a = panelId === null ? null : loaded.items.find((x) => x.id === panelId) || null;
    if (!a) {
      const gone = panelId !== null;
      panelId = null; panelFor = null; panelClose = null; panelHidden = null;
      panelHost.hidden = true;
      panelHost.replaceChildren();
      if (gone) syncQuery();                      // the open agent left the list: the URL does not keep naming it
      return;
    }
    // Q3: a filter that hides the open agent's row leaves its panel open, and the panel says so.
    if (panelHidden) panelHidden.hidden = shownIds.has(a.id);
    if (a === panelFor && panelHost.childElementCount) return;
    panelFor = a;
    panelHost.hidden = false;
    panelHost.replaceChildren(panel(a));
    syncKeyButtons();
  }
  function syncKeyButtons() {
    for (const button of panelHost.querySelectorAll('button')) {
      const id = button.getAttribute('data-extend');
      if (id) button.disabled = extending || extended.has(id);
      if (button.getAttribute('data-revoke')) button.disabled = extending;
      if (button.getAttribute('data-action') === 'revoke-old-keys') button.disabled = checkingOld || extending;
    }
  }
  function markRows() {
    for (const [aid, parts] of rowParts) {
      parts.button.setAttribute('aria-expanded', String(panelId === aid));
      const cls = rowClass(parts.agent);
      if (cls) parts.row.setAttribute('class', cls); else parts.row.removeAttribute('class');
      parts.row.className = cls || '';
      if (panelId === aid) parts.row.setAttribute('aria-current', 'true'); else parts.row.removeAttribute('aria-current');
    }
  }
  const scrollNow = () => { try { return (typeof window !== 'undefined' && Number(window.scrollY)) || 0; } catch { return 0; } };
  function openPanel(aid) {
    if (panelId === null) panelScroll = scrollNow();
    panelId = aid;
    pendingAgent = null;                          // the reader's own choice replaces the URL's
    renderPanel();
    markRows();
    syncQuery();
    if (panelClose && typeof panelClose.focus === 'function') panelClose.focus();
  }
  function closePanel() {
    const aid = panelId;
    panelId = null;
    pendingAgent = null;
    renderPanel();
    markRows();
    syncQuery();
    // A panel the URL opened moved nothing, so there is no place to go back to.
    try { if (panelScroll !== null && typeof window !== 'undefined' && typeof window.scrollTo === 'function') window.scrollTo(0, panelScroll); } catch { /* no window */ }
    const parts = aid ? rowParts.get(aid) : null;
    if (parts && typeof parts.button.focus === 'function') parts.button.focus();
    else if (aid && typeof searchInput.focus === 'function') searchInput.focus();   // its row is hidden by a filter
  }
  function togglePanel(aid) { if (panelId === aid) closePanel(); else openPanel(aid); }
  // Up, Down, Home and End move the focus from row to row; only Enter, Space or a click opens one, so passing over a
  // row reads nothing (kittrial-5bb.597).
  function moveRow(event) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const buttons = [...rowParts.values()].map((parts) => parts.button);
    const to = rowTarget(event.key, buttons.indexOf(event.target), buttons.length);
    if (to === null) return;
    if (typeof event.preventDefault === 'function') event.preventDefault();
    buttons[to].focus();
  }
  if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    const onKeydown = (event) => {
      if (view !== null && ctx.currentView() !== view) {
        if (agentsKeydown === onKeydown) dropAgentsKeydown();
        return;
      }
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || panelId === null || dialogOpen()) return;
      if (typeof event.preventDefault === 'function') event.preventDefault();
      closePanel();
    };
    agentsKeydown = onKeydown;
    document.addEventListener('keydown', onKeydown);
  }
  let extendSelected, refreshBulk, tickTargets;
  const tickExpiring = h('button', { type: 'button', onclick: () => {
    selected.clear();
    for (const t of tickTargets) selected.add(t.agent.id);
    renderLoaded(lastData);
    extendSelected.focus();
  } }, 'Tick these agents');
  function endingLine({ targets, first, hidden, others, blocked, replacements, urgent }) {
    const count = targets.length;
    ending.hidden = !count && !others.length && !blocked;
    if (ending.hidden) {
      ending.removeAttribute('data-ending-soon');
      if (ending.firstChild) ending.replaceChildren();
      return;
    }
    ending.className = 'banner ' + (urgent ? 'crit' : 'warn');
    ending.setAttribute('data-ending-soon', '');
    const words = h('span', null, !count ? 'Sign-ins end soon. ' : null,
      count ? [count === 1 ? '1 sign-in' : `${count} sign-ins end soon`,
        first === null ? (count === 1 ? ' ends soon' : '') : [count > 1 ? ', the first ' : first > Date.now() ? ' ends ' : ' ',
          calendarTime(new Date(first).toISOString(), true)], '. '] : null,
      hidden ? `${hidden} ${count ? 'more' : 'that you can extend'} ${hidden === 1 ? 'is' : 'are'} hidden by the filters. ` : null,
      ownersNamed(others).map(({ name, keys }) => {
        const one = keys.length === 1;
        return `${keys.length} ${one ? 'belongs' : 'belong'} to ${name || 'somebody else'}${urgentEnd(keys)}; `
          + `ask ${name ? 'them' : one ? 'their owner' : 'their owners'} to extend ${one ? 'it' : 'them'}. `;
      }),
      [...replacements].map(([a, keys]) => replacementAdvice(a, keys) + ' '));
    if (!ending.firstChild) ending.append(words);
    else if (ending.firstChild.textContent !== words.textContent) ending.firstChild.replaceWith(words);
    else if (first !== null) {
      const stamp = ending.querySelector('time'), iso = new Date(first).toISOString();
      if (stamp.getAttribute('datetime') !== iso) stamp.setAttribute('datetime', iso);
    }
    tickTargets = targets;
    tickExpiring.disabled = Boolean(extending);
    if (count && !ending.querySelector('button')) ending.append(tickExpiring);
    if (!count) tickExpiring.remove();
  }
  function bulkBar(shown) {
    const chosen = shown.filter((a) => selected.has(a.id) && keysManaged(a));
    const eligible = extendTargets(chosen, 'selected');
    const pending = eligible.filter(t => !extended.has(t.credential.id));
    const summary = expiringSummary(shown, loaded.items.filter(a => !shownIds.has(a.id)), keysManaged, extended);
    const expiring = summary.targets;
    endingLine(summary);
    syncKeyButtons();
    actions.hidden = !shown.length && !extending;
    if (actions.hidden) { buttons.replaceChildren(); return; }
    buttons.replaceChildren(...[
      extendSelected = h('button', { type: 'button', 'data-action': 'extend-selected', disabled: pending.length && !extending ? null : true,
        onclick: () => bulkExtend(pending) }, `Extend selected (${chosen.length})`),
      lastData && lastData.extendAllExpiring ? h('button', { type: 'button', 'data-action': 'extend-all-expiring', disabled: expiring.length && !extending ? null : true,
        onclick: () => bulkExtend(expiring) }, `Extend all expiring (${expiring.length})`) : null,
      chosen.length && !eligible.length && !extending ? h('span', { class: 'small' }, "None of the ticked agents' sign-ins can be extended.") : null,
    ].filter(Boolean));
    // Recount after each success without rebuilding the entire table during a batch.
    refreshBulk = () => bulkBar(shown);
  }
  let afterWrite = false, retryButton = null;
  function showReport(r) {
    afterWrite = Boolean(r);
    reportHost.hidden = !r;
    if (!r) return reportHost.replaceChildren();
    const panel = h('section', { class: 'panel', 'data-bulk-result': r.kind, role: 'status', tabindex: '-1' }, h('div', { class: 'panel-body stack' },
      h('p', null, (() => {
        const gone = r.results.filter((x) => x.gone).length;
        return `${r.done - gone} ${r.kind === 'revoke' ? 'revoked' : 'extended'}` + (gone ? `, ${gone} already gone` : '')
          + `, ${r.refused} refused` + (r.unanswered ? `, ${r.unanswered} no answer` : '') + (r.notSent ? `, ${r.notSent} not sent` : '');
      })()),
      r.stopped ? h('p', { class: 'small', 'data-bulk-stopped': '' }, `Stopped: ${r.stopped.message || 'not allowed'} (${r.stopped.status}). The rest were not sent.`) : null,
      h('ul', { class: 'open-items' }, r.results.map((x) => h('li', { 'data-bulk-item': x.entry.credential.id, 'data-bulk-state': x.state },
        `${x.entry.agent.display_name || x.entry.agent.name} · ${x.entry.credential.id}: `,
        x.state === 'done' ? (r.kind === 'revoke' ? (x.gone ? 'already gone' : 'revoked') :
          isoOf(x.answer?.credential?.expires_at) ? ['extended to ', calendarTime(x.answer.credential.expires_at)] : 'extended')
          : x.state === 'unanswered' ? `no answer${x.status ? ` (${x.status})` : ''}; it may have worked, look again` + (x.status ? serverSaid(x) : '')   // status 0: the text is api.js's own
          : x.state === 'refused' ? x.message : 'not sent')))));
    reportHost.replaceChildren(panel);
    panel.focus();
  }
  // Group by id when known. Keep a separate namespace for display names from partial answers.
  function ownersNamed(entries) {
    const groups = new Map();
    for (const { agent: a, credential } of entries) {
      const id = ownerId(a);
      const name = a.owner_display_name || a.owner_name || id || '';
      const key = id ? 'id:' + id : 'name:' + name;
      if (!groups.has(key)) groups.set(key, { id, name, keys: [] });
      groups.get(key).keys.push(credential);
    }
    const counts = new Map();
    for (const { name } of groups.values()) counts.set(name, (counts.get(name) || 0) + 1);
    return [...groups.values()].map(({ id, name, keys }) => ({ keys, name: counts.get(name) > 1 && id ? `${name} (${id})` : name }));
  }
  // Asked again after every confirmation: another change can begin while the dialog is open or an agent is looked up.
  function nothingSent(kind, targets) {
    const why = extending ? 'another change is still running. Try again when its report is here.'
      : kind === 'extend' && targets.some(t => extended.has(t.credential.id)) ? 'this sign-in was just extended.' : '';
    if (why) toast('Nothing was sent: ' + why, 'crit');
    return Boolean(why);
  }
  async function bulkExtend(targets) {
    if (!targets.length || extending) return;
    const owners = ownersNamed(targets).map(o => o.name || 'its owner');
    const ok = await confirmDialog({ title: `Extend ${targets.length} ${targets.length === 1 ? 'key' : 'keys'}?`, confirmLabel: 'Extend',
      body: h('div', { class: 'stack' },
        ctx.me && ctx.me.superuser ? h('p', { 'data-confirm-owners': '' }, `Owners: ${owners.join(', ')}`) : null,
        h('ul', { class: 'open-items' }, targets.map((t) => h('li', { 'data-confirm-key': t.credential.id },
          `${t.agent.display_name || t.agent.name} · ${t.credential.id} · expires `, calendarTime(t.credential.expires_at),
          t.credential.expires_soon ? h('span', { class: 'chip warn' }, ' ends soon') : null)))) });
    if (!ok || nothingSent('extend', targets)) return;
    const progress = h('span', { class: 'small muted', role: 'status', 'data-bulk-progress': 'extend' });
    actions.append(progress);
    progress.setAttribute('tabindex', '-1');
    progress.focus();
    return sendKeys('extend', targets, progress);
  }
  async function sendKeys(kind, targets, progress) {
    if (nothingSent(kind, targets)) { progress?.remove(); return; }
    showReport(null);
    extending = true;
    if (lastData) renderLoaded(lastData);
    const report = await runBatch(targets, async (t) => {
      if (kind === 'revoke') return ctx.api.revokeAgentCredential(t.agent.id, t.credential.id, t.keep);
      const answer = await ctx.api.extendAgentCredential(t.agent.id, t.credential.id);
      extended.add(t.credential.id);
      if (lastData) refreshBulk();
      return answer;
    }, { kind, onProgress: (n, of) => { if (progress) progress.textContent = `${kind === 'extend' ? 'Extending' : 'Revoking'} ${n} of ${of}…`; } });
    progress?.remove();
    extending = false;
    showReport({ kind, ...report });
    for (const t of targets) historyCache.delete(t.agent.id);
    if (progress && kind === 'extend') selected.clear();
    if (lastData) renderLoaded(lastData);
    await load();
  }
  async function revokeOld(a, shown, button) {
    // A fresh read of this agent first: the set is computed again from what the server says now.
    let fresh;
    try { fresh = await ctx.api.agent(a.id); } catch (error) { toast(describe(error)); return; }
    const entries = revokeOrder(revokeSelection(supersededKeys(fresh), shown));
    if (!entries.length) { toast('No old key is ticked.'); return; }
    const newest = new Set(newestWorkingKeys(fresh));
    if (entries.some((e) => newest.has(e.credential.id))) { toast('Refused: the set would include the newest working key.'); return; }
    const ok = await confirmDialog({ title: `Revoke ${entries.length} old ${entries.length === 1 ? 'key' : 'keys'} of ${fresh.display_name || fresh.name}?`,
      confirmLabel: 'Revoke', danger: true,
      body: h('div', { class: 'stack' },
        ctx.me && ctx.me.superuser ? h('p', { 'data-confirm-owners': '' }, `Owner: ${ownersNamed([{ agent: fresh }])[0].name || 'its owner'}`) : null,
        h('ul', { class: 'open-items' }, entries.map((e) => h('li', { 'data-confirm-key': e.credential.id },
          `${e.credential.id} · ${e.state === 'suspended' ? 'suspended; an operator can still confirm it' :
            e.kind === 'a' ? 'no longer works' : 'older working key'}${e.inUse ? ' · IN USE' : e.uncertain ? ' · last use unknown' : ''}`)))) });
    if (!ok) return;
    const progress = h('span', { class: 'small muted', role: 'status', 'data-bulk-progress': 'revoke' });
    if (button && button.parentNode) button.parentNode.append(progress);
    return sendKeys('revoke', entries.map(e => ({ agent: fresh, credential: e.credential, keep: e.keep })), progress);
  }
  // kittrial-5bb.650.4 Slice 2: ONE lazy read of the signed-in person's cross-project scores, fired
  // after the rows are drawn so the agents read itself is as fast as before; the answer is kept and put on
  // the rows again on every redraw. A refused or failed read leaves the score lines hidden and says nothing else.
  let scoreReport = null;
  let scoresRead = false;
  function readScores() {
    if (scoresRead || !ctx.api || typeof ctx.api.crossScores !== 'function') return;
    scoresRead = true;
    Promise.resolve().then(() => ctx.api.crossScores({ days: 30, limit: 50 })).then((report) => {
      scoreReport = report && typeof report === 'object' ? report : null;
      fillScores();
    }, () => { scoreReport = null; });
  }
  // Each row's score line comes from the answer in hand (no new read): the server's words for a lane that has
  // a row; an agent whose lane has none keeps its line hidden (an agent that has not acted is not "zero": it
  // is unscored). The places are the rows' own elements: nothing is queried for them.
  function fillScores() {
    const rows = scoreRows(scoreReport);
    let shown = 0;
    for (const parts of rowParts.values()) {
      if (!parts.scorePlace) continue;
      const row = parts.actor === null ? null : rows.get(parts.actor);
      const words = row ? laneScoreWords(row) : null;
      parts.scorePlace.textContent = words || '';
      parts.scorePlace.hidden = !words;
      if (words) shown += 1;
    }
    return shown;
  }
  function rememberFocus() {
    const active = document.activeElement;
    if (!active || !active.getAttribute) return;
    let parent = active;
    while (parent && parent !== host) parent = parent.parentNode;
    if (!parent) return;
    const key = ['data-select', 'data-sort', 'data-open-row', 'data-agent-filter', 'data-mine-choice',
      'data-extend', 'data-revoke', 'data-old-key-tick', 'id', 'aria-label', 'data-action'].find(k => active.getAttribute(k));
    if (!key) return;
    return () => {
      const next = [...host.querySelectorAll(active.tagName)].find(el => el.getAttribute(key) === active.getAttribute(key));
      if (next && next !== active && !next.disabled) next.focus({ preventScroll: true });
    };
  }
  function renderLoaded(data) {
    const restore = rememberFocus();
    mount();
    const showFilter = mineShown();
    const shown = sortAgents(visibleItems(), sort.column, sort.direction, { machineVisible: (a) => ownedBy(ctx, a) });
    shownIds = new Set(shown.map((a) => a.id));
    const tableScroll = tableWrap ? [tableWrap.scrollTop || 0, tableWrap.scrollLeft || 0] : [0, 0];
    tableWrap = null;
    const scopeNote = (ctx.me && ctx.me.superuser && unconfirmedOnly)
      ? h('p', { class: 'small muted', 'data-audit-note': 'true' }, 'Showing every loaded agent (audit view): the Mine filter is off while this box is ticked.') : null;
    const ownerShown = showFilter && !(ctx.me && ctx.me.superuser && unconfirmedOnly);
    // A row that needs attention is marked (J2: nothing opens a panel by itself).
    rowParts.clear();
    const rows = shown.map(agentRow);
    // A null argument to replaceChildren is inserted as the text "null" by a browser: only real nodes go in.
    // kittrial-5bb.592 r5 (PM e): the server says complete:false when some project here was read the slower full way
    // (its fast-read index was missing or out of date, or the fast read failed). What is shown is still that read's.
    const incomplete = data && data.complete === false
      ? h('p', { class: 'small banner', role: 'status', 'data-agents-incomplete': '' },
        'Some projects on this page were read the slower, full way this time, so the page took longer to load. What is shown is current.') : null;
    const policyLink = () => h('a', { href: ctx.href('/admin/users?section=agent-credential-policy') },
      'Agent credential policy');
    const warningsOff = ctx.me && ctx.me.superuser && data.credentialWarningsOff
      ? h('p', { class: 'small banner', role: 'status', 'data-credential-warnings-off': '' },
        'Agent credential expiry warnings are off. To turn them on, go to Administration, People & access, ',
        policyLink(), '.') : null;
    const extendAllOff = ctx.me && ctx.me.superuser && data.extendAllExpiring === false
      ? h('p', { class: 'small muted', 'data-extend-all-off': '' },
        'Extend all expiring is off under the installation policy. To turn it on, save Allow Extend all in ',
        policyLink(), '.') : null;
    controls.hidden = false;
    controls.replaceChildren(...[warningsOff, extendAllOff, incomplete, showFilter ? mineFilter(loaded.items) : null, loaded.items.length ? filtersRow() : null, showingLine(ownerShown), scopeNote,
      accountNote(), projectOnlyPanel(), notInPanel(), countLine(data, shown, 'top')].filter(Boolean));
    bulkBar(shown);
    tableArea.replaceChildren(
      shown.length ? tableWrap = h('div', { class: 'table-wrap agent-table-wrap' }, h('table', { class: 'agent-table' },
        h('thead', null, h('tr', null, h('th', { scope: 'col', class: 'col-select' }, h('span', { class: 'visually-hidden' }, 'Select')),
          ...SORT_COLUMNS.map(([c, label]) => sortHeader(c, label)))),
        h('tbody', { onkeydown: moveRow }, rows))) :
      h('div', { class: 'panel' }, searchText.trim()
        ? empty('No matching agents', 'No loaded agent matches this filter.')
        : empty('No agents yet', 'Add an agent for each assistant you run — for example a GitHub Copilot chat working in its own folder.')),
      countLine(data, shown, 'bottom'));
    // The table scrolls inside its own box under its header: a redraw (a tick, a sort) keeps the reader's place in it.
    if (tableWrap && tableScroll[0]) tableWrap.scrollTop = tableScroll[0];
    if (tableWrap && tableScroll[1]) tableWrap.scrollLeft = tableScroll[1];
    renderPanel();
    // A redraw draws the score lines' places again: fill them from the answer already in hand (no new read).
    fillScores();
    if (restore) restore();
  }
  // codexrev M3: each load has a number, and only the latest one's answer, error or busy state reaches the page. An
  // earlier, slower read (the audit box turned on, then off) never replaces what a later read showed.
  let loadSeq = 0;
  async function load() {
    let data;
    const seq = ++loadSeq;
    const latest = () => seq === loadSeq;
    // The agents' region is busy while it is read, every time (kittrial-5bb.525 e r2), and not after a failure.
    host.setAttribute('aria-busy', 'true');
    try { data = await loadAllAgents(ctx.api, { unconfirmed: unconfirmedOnly }); } catch (error) {
      if (!latest()) return;
      // The error takes the panel's place; the open agent waits for the read that works, as the URL's agent does.
      if (panelId !== null) pendingAgent = panelId;
      panelId = null;
      renderPanel();
      tableWrap = null;
      // Nothing of the read before it stays: a search or a filter would draw those rows over the error.
      lastData = null;
      loaded.items = [];
      setPageKey(head, null);
      mount();
      controls.hidden = true;
      controls.replaceChildren();
      bulkBar([]);
      const focused = retryButton && document.activeElement === retryButton;
      tableArea.replaceChildren(errorState(error, load, afterWrite));
      retryButton = tableArea.querySelector('button');
      if (focused) retryButton.focus();
      return;
    } finally { if (latest()) host.removeAttribute('aria-busy'); }
    if (!latest()) return;
    const focused = retryButton && document.activeElement === retryButton;
    retryButton = null;
    afterWrite = false;
    const items = data.items;
    lastData = data;
    if (!extending) extended.clear();             // the batch's own read is the last one begun, so this one came after it
    loaded.items = items;
    // The response carries one decision for the caller's entire visible roster (.596).
    loaded.multipleOwners = typeof data.multipleOwners === 'boolean' ? data.multipleOwners : ownersOf(items).length > 1;
    loaded.owners = ownersOf(items);
    setPageKey(head, typeof data.total === 'number' ? { num: data.total,
      label: unconfirmedOnly ? 'with inferred or unknown scopes' : data.total === 1 ? 'agent' : 'agents', source: 'agents.total' } : null);
    host.removeAttribute('aria-busy');
    // The agent the URL names opens with the first read, and the focus stays where the page put it. One that is not in
    // the list opens nothing and says nothing: the page does not tell whether such an agent exists.
    if (pendingAgent !== null) {
      if (items.some((a) => a.id === pendingAgent)) { panelId = pendingAgent; panelScroll = null; pendingAgent = null; }
      else if (!unconfirmedOnly) pendingAgent = null;   // the audit view is part of the list: it cannot say
    }
    renderLoaded(data);
    if (focused) (reportHost.firstChild || searchInput).focus();
    readProjectRows();
    readScores();
  }
  // Disabling an agent and optionally releasing its held, undelivered claims (kittrial-5bb.510).
  // Owner-only: the disable completes first; the dry run shows what it would release, and the
  // release is a separate, optional second step narrowed to the exact tasks shown by the dry run.
  function disableAndReleaseBlock(agent) {
    const box = h('div', { class: 'stack', 'data-agent-retire': agent.id });
    async function inspectClaims(btn) {
      const dry = await act(btn, () => ctx.api.releaseAgentClaims(agent.id, { dry_run: true })).catch(() => null);
      const claims = [];
      const tasks = [];
      for (const entry of (dry && Array.isArray(dry.planned) ? dry.planned : [])) {
        const pid = entry.project;
        const list = Array.isArray(entry.items) && entry.items.length
          ? entry.items
          : (Array.isArray(entry.tasks) ? entry.tasks.map((id) => ({ id, title: null })) : []);
        for (const item of list) {
          if (item && item.id) {
            claims.push({ project: pid, id: item.id, title: item.title || null });
            if (!tasks.includes(item.id)) tasks.push(item.id);
          }
        }
      }
      pendingReleases.set(agent.id, { claims, tasks, released: null });
      await load();
    }
    const pending = pendingReleases.get(agent.id);
    if (agent.enabled !== false) {
      box.append(h('div', { class: 'copy-row' },
        h('button', { type: 'button', class: 'danger', 'data-action': 'disable-agent', onclick: async (event) => {
          const btn = event.currentTarget;
          const disabled = await act(btn, () => ctx.api.disableAgent(agent.id), { success: 'Agent disabled' }).catch(() => null);
          if (!disabled) return;
          await inspectClaims(btn);
        } }, 'Disable agent')));
      return box;
    }
    const enableBtn = h('button', { type: 'button', class: 'ghost', 'data-action': 'enable-agent', onclick: async (event) => {
      const enabled = await act(event.currentTarget, () => ctx.api.enableAgent(agent.id), { success: 'Agent enabled' }).catch(() => null);
      if (!enabled) return;
      pendingReleases.delete(agent.id);
      await load();
    } }, 'Enable agent');
    if (pending && Array.isArray(pending.released)) {
      const count = pending.released.length;
      box.append(
        h('p', { class: 'small', role: 'status', 'data-claims-released': String(count) },
          count === 1 ? 'Released 1 claim (' + pending.released[0].task + ').'
                      : `Released ${count} claims (${pending.released.map((r) => r.task).join(', ')}).`),
        h('div', { class: 'copy-row' }, enableBtn));
      return box;
    }
    if (pending && Array.isArray(pending.claims)) {
      if (!pending.claims.length) {
        box.append(
          h('p', { class: 'small muted', 'data-open-claims': 'none' }, 'Disabled. Holds no open claims.'),
          h('div', { class: 'copy-row' }, enableBtn));
        return box;
      }
      const shownTasks = pending.tasks.slice();
      box.append(
        h('div', { class: 'stack', 'data-open-claims': 'true' },
          h('p', { class: 'small' },
            pending.claims.length === 1
              ? 'Disabled. This agent still holds 1 open claim:'
              : `Disabled. This agent still holds ${pending.claims.length} open claims:`),
          h('ul', { class: 'open-items' },
            pending.claims.map((c) => h('li', { 'data-claim-task': c.id },
              h('span', { class: 'mono' }, c.id),
              c.title ? [' — ', c.title] : null,
              c.project ? h('span', { class: 'small muted' }, ` (${c.project})`) : null))),
          h('div', { class: 'copy-row' },
            h('button', { type: 'button', 'data-action': 'release-claims', onclick: async (event) => {
              const res = await act(event.currentTarget,
                () => ctx.api.releaseAgentClaims(agent.id, { dry_run: false, tasks: shownTasks }),
                { success: 'Claims released' }).catch(() => null);
              if (!res) return;
              pendingReleases.set(agent.id, { claims: [], tasks: [], released: Array.isArray(res.released) ? res.released : [] });
              await load();
            } }, 'Release its claims'),
            h('button', { type: 'button', class: 'ghost', 'data-action': 'decline-release', onclick: async () => {
              pendingReleases.delete(agent.id);
              await load();
            } }, 'Keep claims'),
            enableBtn)));
      return box;
    }
    box.append(
      h('p', { class: 'small muted' }, 'This agent is disabled.'),
      h('div', { class: 'copy-row' },
        h('button', { type: 'button', 'data-action': 'check-claims', onclick: (event) => inspectClaims(event.currentTarget) }, 'Check open claims'),
        enableBtn));
    return box;
  }
  // The per-agent limit on claimed, undelivered tasks (kittrial-5bb.276). The server
  // refuses a claim past it, so this is where an owner raises it; leaving the box empty
  // clears the setting back to the default. Only the owner (and an administrator) sees
  // this card at all, and the server judges it again on the write.
  function editClaimLimit(agent) {
    const details = h('details', { class: 'deliver' });
    const form = h('form', { class: 'form', novalidate: true },
      field({ id: 'cl-' + agent.id, label: 'Claims it may hold at once',
              type: 'number', value: String(agent.claim_limit == null ? '' : agent.claim_limit),
              hint: `Tasks it has claimed and not yet delivered. ${CLAIM_LIMIT_MIN} to ${CLAIM_LIMIT_MAX}; empty uses the default of 1.` }),
      h('div', null, h('button', { type: 'submit' }, 'Save limit')));
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const raw = formValues(form)['cl-' + agent.id].trim();
      const clear = form.querySelector('#cl-' + agent.id + '-error');
      clear.hidden = true;
      if (raw !== '' && !/^\d+$/.test(raw)) {
        setFieldError(form, 'cl-' + agent.id, `Enter a whole number from ${CLAIM_LIMIT_MIN} to ${CLAIM_LIMIT_MAX}, or leave it empty.`);
        return;
      }
      const value = raw === '' ? null : Number(raw);
      if (value !== null && (value < CLAIM_LIMIT_MIN || value > CLAIM_LIMIT_MAX)) {
        setFieldError(form, 'cl-' + agent.id, `Enter a whole number from ${CLAIM_LIMIT_MIN} to ${CLAIM_LIMIT_MAX}, or leave it empty.`);
        return;
      }
      const saved = await act(form.querySelector('button'), () => ctx.api.updateAgent(agent.id, { claim_limit: value }), { success: 'Limit saved' }).catch(() => null);
      if (saved) load();
    });
    details.append(h('summary', null, 'Change claim limit'), form);
    return details;
  }

  // Folder, and for the owner also machine and notes. Only fields the person changed are sent.
  // Notes is a single-line input because the server refuses control characters including newlines
  // (http_auth.py _agent_text). A refusal for machine or notes sits under its own field;
  // anything else toasts as before.
  function editFolder(agent) {
    const owner = ownedBy(ctx, agent);
    const initialMachine = presentText(agent.machine);
    const initialNotes = presentText(agent.notes);
    const details = h('details', { class: 'deliver' });
    const fields = [field({ id: 'wd-' + agent.id, label: 'Folder on your computer', value: agent.working_directory || '', hint: 'Only you and administrators can see this.' })];
    if (owner) {
      fields.push(field({ id: 'mc-' + agent.id, label: 'Machine', value: initialMachine, hint: 'Which computer it runs on.' }),
        field({ id: 'nt-' + agent.id, label: 'Notes', value: initialNotes, hint: 'Where it runs and how to wake it' }));
    }
    const form = h('form', { class: 'form', novalidate: true }, ...fields, h('div', null, h('button', { type: 'submit' }, 'Save')));
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (owner) {
        setFieldError(form, 'mc-' + agent.id, '');
        setFieldError(form, 'nt-' + agent.id, '');
      }
      const values = formValues(form);
      const body = {};
      const folder = values['wd-' + agent.id].trim();
      if (folder !== (agent.working_directory || '')) body.working_directory = folder;
      if (owner) {
        const machine = values['mc-' + agent.id].trim();
        const notes = values['nt-' + agent.id].trim();
        if (machine !== initialMachine) body.machine = machine;
        if (notes !== initialNotes) body.notes = notes;
      }
      if (!Object.keys(body).length) {
        toast('Nothing changed');
        return;
      }
      if (owner) {
        let invalid = false;
        if (body.machine !== undefined) {
          const bad = forbiddenCharMessage('Machine', body.machine);
          if (bad) { setFieldError(form, 'mc-' + agent.id, bad); invalid = true; }
        }
        if (body.notes !== undefined) {
          const bad = forbiddenCharMessage('Notes', body.notes);
          if (bad) { setFieldError(form, 'nt-' + agent.id, bad); invalid = true; }
        }
        if (invalid) return;
      }
      const saved = await act(form.querySelector('button'), () => ctx.api.updateAgent(agent.id, body), {
        success: 'Saved',
        onError: (error) => {
          const msg = String(error && error.message || '');
          const id = /^machine/.test(msg) ? 'mc-' : /^notes/.test(msg) ? 'nt-' : null;
          if (!id) return false;
          setFieldError(form, id + agent.id, msg);
          return true;
        },
      }).catch(() => null);
      if (saved) load();
    });
    details.append(h('summary', null, owner ? 'Change folder, machine and notes' : 'Change folder'), form);
    return details;
  }
  // Grant or withdraw projects. An agent with none gets only a "no projects yet" note
  // on My work, so this is where that note sends its owner. The server applies the
  // whole change or none of it, and refuses a project the agent's owner cannot open.
  function editProjects(agent) {
    const granted = new Set((agent.projects || []).map((p) => (typeof p === 'string' ? p : p.id)));
    // For an agent this viewer does not own, the list is the OWNER's, not the viewer's
    // (kittrial-5bb.355): the server sends the projects the owner may be granted,
    // limited to the projects this viewer can already see. The rest are listed greyed
    // with the move that fixes it. An older service sends none: keep the old list.
    const ownerProjects = !ownedBy(ctx, agent) && Array.isArray(agent.owner_grantable_projects)
      ? new Set(agent.owner_grantable_projects) : null;
    const choices = ownerProjects ? grantable().filter((p) => ownerProjects.has(p.id)) : grantable();
    const blocked = ownerProjects ? grantable().filter((p) => !ownerProjects.has(p.id)) : [];
    const ownerName = agent.owner_display_name || ownerId(agent);
    const details = h('details', { class: 'deliver', open: granted.size ? null : true });
    const form = h('form', { class: 'form', novalidate: true },
      h('fieldset', { class: 'checks' }, h('legend', null, 'Projects it can work on'),
        choices.length ? choices.map((p) => h('label', { class: 'check', for: `gp-${agent.id}-${p.id}` },
          h('input', { type: 'checkbox', id: `gp-${agent.id}-${p.id}`, name: 'project', value: p.id, checked: granted.has(p.id) ? true : null }), p.name)) :
          (blocked.length ? null : h('p', { class: 'small muted' }, 'You need contributor access to a project first.')),
        blocked.map((p) => h('label', { class: 'check muted', 'data-owner-not-member': p.id },
          h('input', { type: 'checkbox', disabled: true, 'aria-label': `${p.name} (not available to ${ownerName})` }),
          h('span', null, `${ownerName} is not a member of ${p.name}: `,
            ctx.me && (ctx.me.superuser || p.role === 'owner')
              ? h('a', { href: ctx.href(`/p/${p.id}/people`) }, "add them under the project's Members first")
              : "add them under the project's Members first")))),
      h('div', null, h('button', { type: 'submit' }, 'Save projects')));
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      // Keep grants this page cannot show (e.g. a project hidden from this list). A
      // blocked project that is already granted drops out: the server would refuse the
      // whole change if the page sent that grant again.
      const shown = new Set(choices.concat(blocked).map((p) => p.id));
      const chosen = [...granted].filter((id) => !shown.has(id))
        .concat([...form.querySelectorAll('input[name=project]')].filter((i) => i.checked && !i.disabled).map((i) => i.value));
      const saved = await act(form.querySelector('button'), () => saveAgentProjects(ctx, agent.id, chosen), { success: 'Projects saved' }).catch(() => null);
      if (saved) load();
    });
    details.append(h('summary', null, granted.size ? 'Change projects' : 'Grant a project (none yet)'), form);
    return details;
  }
  // What the agent may do, each of its credentials with what it allows, and the way to change either.
  // Setting the scopes issues a new secret that carries them (the server keeps the list on the agent);
  // a credential the agent already has keeps what it allows until it is revoked here.
  function editScopes(agent) {
    const own = Boolean(ctx.me && agent.owner === ctx.me.id);
    const known = Array.isArray(agent.scopes);
    const inferredWarning = agent.scopes_source === 'inferred' ? 'These scopes are inferred. Saving confirms the chosen list as this agent’s stored scopes. ' : '';
    const has = known ? agent.scopes : [];
    const other = otherCredentials(agent);
    const details = h('details', { class: 'deliver', 'data-panel': 'agent-scopes', open: !known || other.length || credentialsOf(agent).filter(works).length > 1
      || credentialsOf(agent).some((c) => c.expires_soon && works(c)) ? true : null });
    const rows = credentialsOf(agent).slice().reverse().map((c) => {
      const working = works(c);
      const row = h('li', { class: 'copy-row', 'data-credential': c.id, 'data-working': String(working), 'data-differs': String(other.includes(c)),
        'data-suspended': suspendedHeld(c) ? 'true' : null },
        signInLabel(c), ' ', h('span', null, c.label || c.id, ' ', h('span', { class: 'small muted' },
          working ? ['issued ', calendarTime(c.created_at), ' · '] : null, 'allows ', scopeNames(c.scopes))),
        other.includes(c) ? h('span', { class: 'chip warn' }, known ? 'Allows something else' : 'Differs') : null);
      if (working) row.append(expiryLine(c, calendarTime));
      if (working && agent.enabled !== false && canExtendScope(c)) row.append(extensionButton(
        agent, c, () => { sendKeys('extend', [{ agent, credential: c }]); }));
      if ((working || suspendedHeld(c)) && agent.enabled !== false) row.append(h('button', { type: 'button', class: 'danger', 'data-revoke': c.id, 'aria-label': 'Revoke credential ' + (c.label || c.id), onclick: async (event) => {
        if (!(await confirmDialog({ title: 'Revoke this credential?', body: 'Anything still using its secret stops working immediately.', confirmLabel: 'Revoke', danger: true }))) return;
        return sendKeys('revoke', [{ agent, credential: c }]);
      } }, 'Revoke'));
      return row;
    });
    // Ticked: what it has; every agent can read. Only its own account may give it more.
    const ticked = new Set(known ? ['read', ...has] : ['read']);
    const form = h('form', { class: 'form', novalidate: true },
      h('fieldset', { class: 'checks' }, h('legend', null, 'What it may do'),
        SCOPES.map(([scope, label]) => h('label', { class: 'check', for: `sc-${agent.id}-${scope}` },
          h('input', { type: 'checkbox', id: `sc-${agent.id}-${scope}`, name: 'scope', value: scope, checked: ticked.has(scope) ? true : null,
            disabled: scope === 'read' || (!own && !has.includes(scope)) ? true : null }), label)),
        h('p', { class: 'small muted' }, own ? inferredWarning + 'Every agent can read. Keep “Deliver and review” ticked so the agent can deliver its own work (whether it also reviews other people’s deliveries is set by its worker/reviewer role, not by removing this scope). To remove a scope from an existing agent, untick it, click “Save and issue a new secret”, and click “Revoke” on the older credential above. Saving issues a new secret that carries exactly these, and a later new secret carries them too. A credential it already has keeps what it allows until you revoke it above.' :
          'Only the agent’s own account may give it more than it has; you may take something away (except Read, which every agent has). To remove a scope, untick it, click “Save and issue a new secret”, and click “Revoke” on the older credential above. Saving issues a new secret.')),
      h('p', { class: 'error', role: 'alert', hidden: true }),
      h('div', null, h('button', { type: 'submit' }, 'Save and issue a new secret')));
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const problem = form.querySelector('p[role=alert]');
      const chosen = [...form.querySelectorAll('input')].filter((i) => i.getAttribute('name') === 'scope' && i.checked && (i.value === 'read' ? (own || !known || has.includes('read')) : !i.disabled)).map((i) => i.value);
      problem.hidden = chosen.length > 0;
      problem.textContent = chosen.length ? '' : 'Tick at least one.';
      if (!chosen.length) return;
      const owner = routeOwner(ctx);
      if (!(await confirmDialog({ title: 'Set what it may do and issue a new secret?',
        body: inferredWarning + `${agent.name} will have: ${chosen.join(', ')}. A new credential with exactly these is created and its secret is shown once.`, confirmLabel: 'Issue new secret', owner }))) return;
      if (!owner.isCurrent()) return;
      let result;
      try { result = await act(form.querySelector('button'), () => ctx.api.issueAgentCredential(agent.id, chosen), { success: null }); } catch { return; }
      if (!owner.isCurrent()) {
        notifyLeftBeforeSecret(ctx, 'rotation', agent.display_name || agent.name);
        return;
      }
      const fresh = await ctx.api.agent(agent.id).catch(() => agent);
      const certificate = await agentCertificate(ctx);
      if (!owner.isCurrent()) {
        notifyLeftBeforeSecret(ctx, 'rotation', fresh.display_name || fresh.name);
        return;
      }
      toast('New secret issued');
      setupDialog(ctx, { agent: fresh, setup: result && result.setup }, { secret: result && result.credential && result.credential.secret, certificate,
        issued: result && result.credential ? { credential: result.credential, agent } : null });
      load();
    });
    details.append(h('summary', null, known ? 'What it may do' : 'What it may do (choose)'),
      rows.length ? h('ul', { class: 'open-items' }, rows) : h('p', { class: 'small muted' }, 'It has no credential on record.'),
      agent.enabled === false ? h('p', { class: 'small muted' }, 'This agent is disabled: enable it before it gets a new secret.') :
        (!known || agent.scopes_source === 'inferred') && !own ? h('p', { class: 'small muted', 'data-owner-choice': 'true' },
          'Only this agent’s own account may choose or confirm its scopes when they are unknown or inferred. Ask that account before issuing a new secret.') : form);
    return details;
  }
  load();

  function grantable() {
    return ctx.projects.filter((p) => !p.archived && ['owner', 'coordinator', 'contributor', 'superuser'].includes(p.role));
  }
  const projects = grantable();
  const accountOptions = (accounts) => accounts.map((u) => [u.id, (u.display_name || u.username || u.id) + (u.id === ctx.me.id ? ' (you)' : '')]);
  const ownerField = ctx.me && ctx.me.superuser ? field({ id: 'a-owner', type: 'select', label: 'Account that owns this agent', value: ctx.me.id,
    options: [[ctx.me.id, 'Your account']],
    hint: 'A superuser may create for another account. You see its first secret; that account can issue a new one. Projects must be available to that account.' }) : null;
  const form = h('form', { class: 'form', novalidate: true },
    ownerField,
    h('p', { class: 'banner', role: 'status', 'data-account-error': '', hidden: true }, 'Could not load other accounts. Reload this page to choose another account; your draft stays here until creation succeeds.'),
    h('div', { class: 'form-row' },
      field({ id: 'a-name', label: 'Agent name', hint: 'How colleagues will see it, e.g. “Kestrel”.', required: true, maxlength: 40 }),
      field({ id: 'a-tool', label: 'Runs in', placeholder: 'GitHub Copilot in VS Code', hint: 'Optional. Only a label, for example GitHub Copilot in VS Code, Claude Code, Codex, or a Linux command-line agent. It does not choose how the agent runs.' })),
    field({ id: 'a-dir', label: 'Folder on your computer', placeholder: 'C:\\Users\\you\\agents\\kestrel', hint: 'The folder this agent works in (any agent’s folder; for VS Code, the folder you open). Its setup file goes here. Only you and administrators can see it.' }),
    h('fieldset', { class: 'checks' }, h('legend', null, 'Projects it can work on'),
      projects.length ? projects.map((p) => h('label', { class: 'check', for: 'ap-' + p.id }, h('input', { type: 'checkbox', id: 'ap-' + p.id, name: 'project', value: p.id }), p.name)) :
        h('p', { class: 'small muted' }, 'You need contributor access to a project first.'),
      h('p', { class: 'small muted' }, 'It works as a contributor and can never do more than its owning account can in that project.')),
    h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Add agent')));
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const v = formValues(form);
    const name = v['a-name'].trim();
    if (name.length < 2) return setFieldError(form, 'a-name', 'Give the agent a name of at least 2 characters.');
    setFieldError(form, 'a-name', '');
    const owner = routeOwner(ctx);
    const chosen = [...form.querySelectorAll('input[name=project]:checked')].map((i) => i.value);
    // The duplicate-name check sees every name the new agent's account already uses
    // (kittrial-5bb.561 r2): the new agent's owner is the chosen account for a superuser,
    // else the caller. Falls back to the loaded page when that read fails.
    const targetOwner = ownerField ? v['a-owner'] : (ctx.me && ctx.me.id);
    let pool = loaded.items;
    let poolNote = 'among the agents shown';
    try {
      const listed = await ctx.api.agents();
      if (listed && Array.isArray(listed.items)) {
        pool = listed.items.filter((a) => !targetOwner || ownerId(a) === targetOwner);
        poolNote = 'among every agent name that account uses';
      }
    } catch { pool = loaded.items; }
    if (!owner.isCurrent()) return;
    const dup = duplicateNamed(pool, name);
    if (dup) {
      const warned = await confirmDialog({ title: 'An agent already has this name', body: duplicateWarning(dup) + ` (checked ${poolNote}).`, confirmLabel: 'Create anyway', owner });
      if (!warned || !owner.isCurrent()) return;
    }
    if (!owner.isCurrent()) return;
    // A name whose secret file would clash with another of your agents (409), or an
    // invalid name (422), is explained next to the name field in the server's words.
    const created = await act(form.querySelector('button[type=submit]'), () => ctx.api.createAgent({ name, tool: v['a-tool'].trim(), working_directory: v['a-dir'].trim(), projects: chosen, ...(ownerField ? { owner: v['a-owner'] } : {}) }), {
      success: null,
      onError: (e) => { if (e.status === 409 || e.status === 422) { setFieldError(form, 'a-name', e.message); return true; } return false; },
    }).catch(() => null);
    if (!created) return;
    form.reset();
    const createdName = (created.agent && (created.agent.display_name || created.agent.name)) || name;
    if (!owner.isCurrent()) {
      notifyLeftBeforeSecret(ctx, 'create', createdName);
      return;
    }
    const certificate = await agentCertificate(ctx);
    if (!owner.isCurrent()) {
      notifyLeftBeforeSecret(ctx, 'create', createdName);
      return;
    }
    toast('Agent added');
    setupDialog(ctx, created, { secret: created.credential && created.credential.secret, certificate, created: true });
    load();
  });

  const page = h('div', { class: 'stack' },
    head,
    filter, host,
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Add an agent')), h('div', { class: 'panel-body' }, form)));
  if (ownerField) {
    // The accounts fill the owner choice in place; the form is already on the page.
    ctx.api.accounts().then((data) => {
      const accounts = data.items.filter((u) => !u.disabled);
      const select = form.querySelector('#a-owner');
      if (!accounts.length || !select) return;
      const chosen = select.value;
      select.replaceChildren(...accountOptions(accounts).map(([value, label]) => h('option', { value, selected: value === chosen }, label)));
      select.value = chosen;
    }).catch(() => { form.querySelector('[data-account-error]').hidden = false; });
  }
  return page;
}

// ---- one-time setup dialog ---------------------------------------------------
//
// Shown once after creation, and from the agent's card. The secret appears only on the "Save your
// secret" screen, in the lines to paste and behind their Copy button. Everything that can be saved to disk or pasted into the agent's chat is built
// by agentSetup.js from secretlessPayload(), which never reads the credential.

export const SETUP_PROMPT_LABEL = 'Copy setup prompt (creates the files)';

const canSaveToFolder = () => typeof window.showDirectoryPicker === 'function' && Boolean(window.isSecureContext);
let lastAgentFolderHandle = null;
const PAYLOAD_META = new WeakMap();
export const WIZARD_STORAGE_KEY = 'orchestra.agentSetup.v1';

// The service's own certificate, when it has one: the route is served only by an https service
// that was given a certificate, so a plain-http install or the first-install tunnel simply has
// none and the dialog says nothing about certificates. A failed read is not an error here.
async function agentCertificate(ctx) {
  try { const data = await ctx.api.certificate(); return data && data.certificate ? data : null; } catch { return null; }
}

// Saves that certificate as a file, in one click. The bytes are the ones the fingerprint above was
// computed from. This is for the person: the kit writes no setting that names it (review
// 01a12408, item 2), because the extension asks the person to trust the server on first contact.
function saveCertificate(certificate, file) {
  const blob = new Blob([certificate.certificate], { type: 'application/x-pem-file' });
  const url = URL.createObjectURL(blob);
  const link = h('a', { href: url, download: file.name });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  toast('Certificate saved as ' + file.name);
}

// Writes .orchestra/agent.json and .orchestra/AGENT.md into a folder the user picks and appends
// .orchestra/ to an EXISTING .gitignore that lacks it. Creates or rewrites nothing else: the VS
// Code workspace settings are the extension's own "Orchestra Bridge: Set up" command's work since
// extension 0.9.0 (kittrial-5bb.203 review 01a12408, item 2). `files` is [[name, text], ...] built
// from the secretless payload. Remembers the last picked folder handle so subsequent saves start
// in the same directory instead of resetting to Documents (kittrial-5bb.329).
async function saveSetupFiles(files) {
  let root;
  try {
    root = await window.showDirectoryPicker({
      id: 'orchestra-agent',
      mode: 'readwrite',
      ...(lastAgentFolderHandle ? { startIn: lastAgentFolderHandle } : {}),
    });
  } catch (error) {
    if (error && error.name === 'AbortError') return { cancelled: true };
    throw error;
  }
  lastAgentFolderHandle = root;
  if (root.queryPermission && (await root.queryPermission({ mode: 'readwrite' })) !== 'granted') {
    const granted = root.requestPermission ? await root.requestPermission({ mode: 'readwrite' }) : 'denied';
    if (granted !== 'granted') throw Object.assign(new Error('Write permission was not granted'), { name: 'NotAllowedError' });
  }
  const missing = (error) => error && (error.name === 'NotFoundError' || error.name === 'TypeMismatchError');
  let dir = null;
  try { dir = await root.getDirectoryHandle('.orchestra'); } catch (error) { if (!missing(error)) throw error; }
  const existing = [];
  if (dir) {
    for (const [name] of files) {
      try { await dir.getFileHandle(name); existing.push('.orchestra/' + name); } catch (error) { if (!missing(error)) throw error; }
    }
  }
  if (existing.length) {
    const replace = await confirmDialog({
      title: 'Replace the existing setup files?',
      body: `${root.name} already has ${existing.join(' and ')}. Replacing points this folder at the new agent. Nothing else in the folder changes.`,
      confirmLabel: 'Replace', danger: true,
    });
    if (!replace) return { cancelled: true };
  }
  dir = dir || await root.getDirectoryHandle('.orchestra', { create: true });
  const written = [];
  for (const [name, text] of files) {
    const handle = await dir.getFileHandle(name, { create: true });
    const out = await handle.createWritable();
    await out.write(text);
    await out.close();
    written.push('.orchestra/' + name);
  }
  let ignore = null;
  try { ignore = await root.getFileHandle('.gitignore'); } catch (error) { if (!missing(error)) throw error; }
  if (ignore) {
    const current = await ignore.getFile();
    const additionText = setupText.gitignoreAppend(await current.text());
    if (additionText) {
      const out = await ignore.createWritable({ keepExistingData: true });
      await out.seek(current.size);
      await out.write(additionText);
      await out.close();
      written.push('.gitignore (added .orchestra/)');
    }
  }
  return { written, folder: root.name };
}

function fileBlock(title, text, folder, relative) {
  const destination = setupText.destinationPath(folder, relative);
  const name = relative.split('/').pop();
  return h('section', { class: 'setup-block', 'aria-label': title },
    h('div', { class: 'copy-row' },
      h('h3', { class: 'small' }, title),
      copyButton('Copy', text, { ariaLabel: 'Copy ' + name + ' contents', what: name }),
      copyButton('Copy path', destination.path, { ariaLabel: 'Copy the path to save ' + name, what: 'Path' })),
    h('p', { class: 'small muted' }, 'Save as ', h('code', { class: 'path' }, destination.path),
      destination.relative ? ' (no folder is recorded for this agent, so this path is relative to its folder)' : null),
    h('pre', { class: 'json' }, text));
}

// kittrial-5bb.578: one text as a file the browser saves (the credential file, agent.json, AGENT.md).
function downloadText(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
  const link = h('a', { href: url, download: name });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// kittrial-5bb.578: what the signed-out invite page offers ONCE, straight after the invite made the
// account's pre-approved agent: the same credential lines and folder files New agent's dialog gives
// (the certificate too, when the service has one), without the wizard, which needs a session. The
// secret lives in this node only; the page keeps it nowhere else.
export async function inviteSetupBlock(ctx, created, secret) {
  const certificate = await agentCertificate(ctx);
  const payload = setupText.secretlessPayload(created, location.origin);
  PAYLOAD_META.set(payload, { certificate, bridgeServer: location.origin });
  const os = setupText.detectOs();
  const files = [['agent.json', setupText.agentJson(payload)],
    ['AGENT.md', setupText.agentGuide(payload, { hasCertificate: Boolean(certificate) })]];
  const lines = setupText.credentialFileLines(location.origin, certificate ? certificate.sha256 : null, secret);
  const saveStatus = h('p', { class: 'small', role: 'status', hidden: true });
  const folderButton = canSaveToFolder() ? h('button', { type: 'button', 'data-action': 'save-files', onclick: async () => {
    try {
      const result = await saveSetupFiles(files);
      if (!result.cancelled) { saveStatus.textContent = `Saved in ${result.folder}: ${result.written.join(', ')}.`; saveStatus.hidden = false; }
    } catch (error) { saveStatus.textContent = 'Could not save the files: ' + ((error && error.message) || 'unknown error'); saveStatus.hidden = false; }
  } }, 'Save .orchestra files to the agent folder…') : null;
  return h('section', { class: 'stack', 'data-invite-setup': 'true' },
    h('div', { class: 'copy-row' }, h('h2', { class: 'small' }, `Your agent ${payload.name}`),
      payload.agentId ? idBadge(payload.agentId, { what: 'Agent ID' }) : null),
    secretNotice(false),
    secretLinesBlock(payload, secret, os),
    h('div', { class: 'copy-row' },
      h('button', { type: 'button', class: 'primary', 'data-action': 'download-credential',
        onclick: () => downloadText(payload.secretFile.name, lines) }, 'Download the credential file'),
      certificate ? h('button', { type: 'button', 'data-action': 'save-certificate',
        onclick: () => saveCertificate(certificate, payload.certificateFile) }, 'Save the certificate') : null),
    h('p', { class: 'small', 'data-download-warning': 'true' }, 'This file holds a secret. Run Orchestra Bridge: Set up in VS Code next: it moves this file out of Downloads and deletes the copy. If you don’t use the Bridge, move it yourself and empty it from Downloads.'),
    h('p', { class: 'small muted' }, 'The two files below hold no secret; they go in the agent’s folder under .orchestra/.'),
    h('div', { class: 'copy-row' }, folderButton,
      ...files.map(([name, text]) => h('button', { type: 'button', 'data-action': 'download-' + name,
        onclick: () => downloadText(name, text) }, 'Download ' + name))),
    saveStatus,
    more(fileBlock(setupText.CONFIG_PATH, files[0][1], null, setupText.CONFIG_PATH),
      fileBlock(setupText.GUIDE_PATH, files[1][1], null, setupText.GUIDE_PATH)));
}

export const SCREEN_TITLES = Object.freeze({
  system: 'Your computer',
  role: 'What this agent does',
  'cert-save': 'Save the certificate',
  'cert-move': 'Move the certificate',
  secret: 'Save your secret',
  restrict: 'Restrict the file',
  rewrite: 'Update the credential options',
  test: 'Test it',
  files: 'Save the agent’s files',
  vscode: 'Set up in VS Code',
  resume: 'Start the agent',
});

// One line per curl error the person may see when the test fails (kittrial-5bb.275, .328 & .524).
export const CURL_ERROR_LINES = Object.freeze({
  2: 'curl exit 2 / cacert does not exist: either <your-name> was left in the credential file (run the command on “' + SCREEN_TITLES.rewrite + '”) or the certificate is still in Downloads without its leading dot (run the command on “' + SCREEN_TITLES['cert-move'] + '”).',
  77: 'curl exit 77: curl could not read the cacert file — run the command on “' + SCREEN_TITLES['cert-move'] + '”, then run “' + SCREEN_TITLES.rewrite + '” so cacert points to your real user folder.',
  60: 'curl exit 60: the certificate is not in this machine’s trust store — save the service’s certificate and keep the cacert line in the credential file.',
  35: 'curl exit 35: the TLS handshake failed (wrong address or a proxy speaking plain HTTP to the https port).',
  26: 'curl exit 26: cannot read the config file — the file name is wrong or Notepad added .txt.',
  401: 'HTTP 401: the secret or the header line is wrong.',
  'connect-to': 'Different address (NAT, forward or proxy): if an agent machine reaches the server only through another address, the set-up test fails because the commands use the server’s public_url; a connect-to line in the .curlrc file fixes it.',
});

// ": read, tasks" for a list of scopes, or "" when the server sent none (an older service).
function scopeList(scopes) {
  return Array.isArray(scopes) && scopes.length ? ': ' + scopes.join(', ') : '';
}
// The agent's other live credentials after a new one is issued: they still work
// until revoked, so offer the revoke (POST /v1/agents/{id}/credentials/{cid}/revoke).
function olderCredentials(ctx, agent, newId) {
  const live = credentialsOf(agent).filter((c) => c.id !== newId && works(c));
  if (!live.length) return h('p', { class: 'small muted' }, 'Any earlier credential for this agent keeps working until it is revoked.');
  const pending = new Map();   // credential id -> its Revoke button; only this agent's own credentials
  const left = () => live.filter((c) => pending.has(c.id));
  const sentence = (n) => (n ? `This agent now has ${n + 1} working credentials: the new one and ${n} earlier ${n === 1 ? 'one' : 'ones'}. The earlier ${n === 1 ? 'one keeps' : 'ones keep'} working until revoked. Revoke ${n === 1 ? 'it' : 'them'} once the agent uses the new secret.`
    : 'Only the new credential works now.');
  const note = h('p', { class: 'small', 'data-credential-total': String(live.length + 1) }, sentence(live.length));
  const wrap = h('div', { class: 'setup-block', 'data-older-credentials': String(live.length) });
  let all = null;
  // Keeps the sentence, the counts and the revoke-all button true after every revocation.
  const refresh = () => {
    const n = left().length;
    note.setAttribute('data-credential-total', String(n + 1));
    wrap.setAttribute('data-older-credentials', String(n));
    note.textContent = sentence(n);
    if (all && n > 1) {
      all.setAttribute('aria-label', `Revoke the ${n} older credentials`);
      all.textContent = `Revoke the ${n} older credentials`;
    } else if (all) {
      all.remove();
      all = null;
    }
  };
  const revokeOne = async (c, button) => {
    await act(button, () => ctx.api.revokeAgentCredential(agent.id, c.id), { success: 'Credential revoked' });
    pending.delete(c.id);
    button.replaceWith(h('span', { class: 'chip plain' }, 'Revoked'));
    refresh();
  };
  if (live.length > 1) {
    all = h('button', { type: 'button', class: 'danger', 'data-action': 'revoke-older',
      'aria-label': `Revoke the ${live.length} older credentials`, onclick: async () => {
        const n = left().length;
        if (!(await confirmDialog({ title: `Revoke the ${n} older credentials?`,
          body: `${agent.name || agent.display_name} keeps only the new credential. Anything still using the secret of an older one stops working immediately.`,
          confirmLabel: `Revoke ${n}`, danger: true }))) return;
        for (const c of left()) {
          try { await revokeOne(c, pending.get(c.id)); } catch { return; }
        }
      } }, `Revoke the ${live.length} older credentials`);
  }
  wrap.append(note);
  if (all) wrap.append(all);
  wrap.append(
    h('ul', { class: 'open-items' }, live.map((c) => {
      const row = h('li', { class: 'copy-row' }, h('span', null, c.label || c.id, ' ', h('span', { class: 'small muted' }, 'issued ', time(c.created_at), ' · allows ', scopeNames(c.scopes))));
      const button = h('button', { type: 'button', class: 'danger', 'aria-label': 'Revoke credential ' + (c.label || c.id), onclick: async (event) => {
        if (!(await confirmDialog({ title: 'Revoke this credential?', body: 'Anything still using its secret stops working immediately.', confirmLabel: 'Revoke', danger: true }))) return;
        try { await revokeOne(c, button); } catch { /* act() showed the error */ }
      } }, 'Revoke');
      pending.set(c.id, button);
      row.append(button);
      return row;
    })));
  return wrap;
}

const activeRouteLeaveCallbacks = new Set();

function currentRouteKey() {
  try { return (location.hash || '').replace(/^#/, ''); } catch { return ''; }
}

// kittrial-5bb.597: the Agents page writes its own query (the open agent, sort, search, filters) without leaving the
// page, so there only the path says where the person is. A one-time secret issued while the panel is closed or the
// table sorted must still be shown. Every other route keeps its query (#/setup?agent= names the agent).
function ownedRouteKey() {
  const route = currentRouteKey();
  return route.split('?')[0] === '/agents' ? '/agents' : route;
}

function routeOwner(ctx) {
  const view = ctx && typeof ctx.currentView === 'function' ? ctx.currentView() : null;
  const route = ownedRouteKey();
  return {
    isCurrent() {
      if (view !== null && ctx.currentView() !== view) return false;
      return ownedRouteKey() === route;
    },
    onLeave(fn) {
      activeRouteLeaveCallbacks.add(fn);
      return () => activeRouteLeaveCallbacks.delete(fn);
    },
  };
}

// When an already-started credential write finishes after leaving My agents, never mount the
// secret over another page and never drop it silently: tell the person how to recover.
// On Sign in (no active session), show an anonymous notice with no agent name or secret;
// invite routes stay excluded.
function notifyLeftBeforeSecret(ctx, kind, name) {
  if (!ctx || (typeof ctx.isInvitePage === 'function' && ctx.isInvitePage()) || currentRouteKey().startsWith('/invite/')) return;
  if (!ctx.me) {
    if (kind === 'rotation') {
      toast("A new secret was issued before your session ended. Sign in, issue another from the agent's card and revoke the unused credential.", 'crit');
      return;
    }
    toast('An agent was created before your session ended. Sign in, open its card in Agents and issue a new secret.', 'crit');
    return;
  }
  const label = name || 'your agent';
  if (kind === 'rotation') {
    toast(`New secret issued for ${label}, but you left Agents before it was shown. Return to Agents to issue another secret and revoke the unused credential.`, 'crit');
    return;
  }
  toast(`Agent ${label} was created, but you left Agents before its secret was shown. Return to Agents to open setup and issue a new secret.`, 'crit');
}

// Reopens the setup dialog from the card, from the agent's CURRENT secretless record.
async function reopenSetup(ctx, agentId, button) {
  const owner = routeOwner(ctx);
  let agent;
  try { agent = await act(button, () => ctx.api.agent(agentId)); } catch { return; }
  const certificate = await agentCertificate(ctx);
  if (!owner.isCurrent()) return;
  setupDialog(ctx, { agent }, { secret: null, certificate });
}

function readWizardStorage() {
  try {
    if (typeof sessionStorage === 'undefined') return null;
    const raw = sessionStorage.getItem(WIZARD_STORAGE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch { return null; }
}

// The open wizards: { dispose, state }.
const activeSetupWizards = new Set();
// kittrial-5bb.597 r2: new secrets issued while another one is on screen, each { ctx, source, options, owner }. A
// secret is shown once, so nothing but the person takes it away: the next one opens when they close the one shown.
const waitingSecrets = [];

// The page is left: a secret still waiting is never mounted over another page, and never dropped in silence.
function leaveWaitingSecret({ ctx, source, options }) {
  const agent = (source && source.agent) || {};
  notifyLeftBeforeSecret(ctx, options.created ? 'create' : 'rotation', agent.display_name || agent.name);
}
function showWaitingSecret() {
  const next = waitingSecrets.shift();
  if (!next) return;
  if (next.owner.isCurrent()) setupDialog(next.ctx, next.source, next.options);
  else { leaveWaitingSecret(next); showWaitingSecret(); }
}

// One set-up takes the place of another on the same page: what waits keeps waiting.
function closeOpenWizards() {
  for (const wizard of [...activeSetupWizards]) wizard.dispose();
}

export function closeSetupWizard() {
  const waiting = waitingSecrets.splice(0);
  for (const wizard of [...activeSetupWizards]) wizard.dispose();
  // Told once the wizards are gone: a toast is drawn inside the open dialog and would go with it.
  waiting.forEach(leaveWaitingSecret);
  for (const notify of [...activeRouteLeaveCallbacks]) notify();
}

function writeWizardStorage(state) {
  try {
    if (typeof sessionStorage === 'undefined') return;
    const chosen = state.routeChosen === true;
    // Secretless: the agent, the path (Bridge 0.14+ or not), pending create order, the screen, the system and the role.
    sessionStorage.setItem(WIZARD_STORAGE_KEY, JSON.stringify({
      agentId: state.agentId,
      screen: state.screen,
      bridge: chosen ? state.bridge !== false : true,
      runs: chosen ? state.runs : null,
      routeChosen: chosen,
      createOrder: state.createOrder === true,
      os: state.os,
      role: state.role || 'worker',
      noproxy: state.noproxy === true,
      wokenExternally: state.wokenExternally === true,
    }));
  } catch { /* ignore storage errors */ }
}

export function clearWizardStorage() {
  try {
    if (typeof sessionStorage === 'undefined') return;
    sessionStorage.removeItem(WIZARD_STORAGE_KEY);
  } catch { /* ignore storage errors */ }
}

// ---- the set-up wizard: one action per screen (kittrial-5bb.348) --------------
//
// James at the office (2026-10-20): "Minimize the amount of instructions and text visible at any
// time to just the task at hand." Each screen shows a short title, at most two short sentences,
// its ONE action (a button, a choice, or one command with its Copy button), and Back / Next; any
// explanation is behind a collapsed "More about this". Only the current screen is in the dialog:
// another screen's commands are not hidden, they are absent. The screens and their order are
// setupText.screenPlan(): a computer whose VS Code has Orchestra Bridge 0.14 or later takes the
// short path (its Set up fetches and checks the certificate, tests the connection and writes the
// agent's files), any other the longer one.
//
// The secret: it is shown once, on the "Save your secret" screen only, inside the lines the person
// pastes into the credential file (setupText.credentialFileLines). It is never stored (the wizard's
// sessionStorage holds the agent id, the path, the screen, the system and the role), never written
// to the folder files or the prompts, and never put on a command line: the commands only name the
// file.

const RUNS_CHOICES = Object.freeze([
  ['yes', 'bridge', 'VS Code with Orchestra Bridge 0.14 or later'],
  ['no', 'older', 'VS Code with an older Bridge, or none yet'],
  ['none', 'none', 'No Bridge: Claude Code, Codex, a command-line agent'],
]);
//: The numbered step of the released three-step wizard, mapped to a screen of the new one, so a
//: wizard left open across the upgrade resumes near where it was.
function oldStepScreen(step, bridge) {
  return { 1: 'secret', 2: bridge ? 'vscode' : 'files', 3: 'resume' }[step] || null;
}
//: Screens whose Next first checks that the agent reached Orchestra during the screen (.329).
const CHECKED_SCREENS = Object.freeze(['test', 'vscode']);

// What the fingerprint is for, and what comparing it does and does not prove (review 01a12408,
// items 2 and 4): behind "More about this" on the certificate screen, and on the VS Code screen
// when the service has its own certificate.
function fingerprintNotes(certificate) {
  return [
    h('p', { class: 'small muted' }, 'SHA-256 fingerprint: ', h('code', { class: 'path', 'data-fingerprint': certificate.sha256 }, certificate.sha256)),
    h('p', { class: 'small muted' }, 'In VS Code run “Orchestra Bridge: Set up”: it will show this fingerprint when it first reaches the server — compare it before you trust it.'),
    h('p', { class: 'small muted' }, 'What that comparison proves: the extension reached the same endpoint this page did. What it does not: this page and this string came over the same connection, so anyone who can serve this page can serve his own certificate and his own fingerprint. The independent source is you, on the server: run openssl x509 -in <the certificate file> -noout -fingerprint -sha256 there and compare that value.'),
  ];
}

function more(...body) {
  return h('details', { class: 'small', 'data-more': 'true' }, h('summary', null, 'More about this'), ...body);
}

function osWords(os) {
  return setupText.osKind(os) === 'posix'
    ? { shell: 'a terminal', editor: 'a text editor', palette: os === 'macos' ? 'Cmd+Shift+P' : 'Ctrl+Shift+P' }
    : { shell: 'PowerShell', editor: 'Notepad', palette: 'Ctrl+Shift+P' };
}

// One command for the chosen system, with its Copy button. A long command (the self-check, a
// rewrite) would fill the screen, so it is the Copy button with the text behind "Show the command"
// (kittrial-5bb.348: minimal text on a screen).
const LONG_COMMAND = 160;
function commandLine(text, what) {
  if (text.length <= LONG_COMMAND) {
    return h('div', { class: 'setup-line', 'data-command': what },
      h('div', { class: 'copy-row' }, h('code', { class: 'path' }, text), copyButton('Copy', text, { ariaLabel: 'Copy the ' + what, what })));
  }
  // Then the Copy button IS the screen's one action: a primary button that says what it copies.
  const copyLong = copyButton('Copy the command', text, { ariaLabel: 'Copy the ' + what, what });
  copyLong.className = 'primary';
  return h('div', { class: 'setup-line', 'data-command': what, 'data-long-command': 'true' },
    h('div', { class: 'copy-row' }, copyLong),
    h('details', { class: 'small' }, h('summary', null, 'Show the command'), h('code', { class: 'path' }, text)));
}

// The body of the "Save your secret" screen with a secret in hand. `secretValue` is the fresh
// secret: the dialog's own (straight after creation) or a credential issued on this screen. This is
// the ONLY place a secret is rendered: in the lines to paste, behind their Copy button.
// kittrial-5bb.456 items 3, 4 and 6: the secret screen says that the secret must be saved now and how,
// that it is never pasted into a chat, and, straight after creation, that nothing is lost if it is not.
function secretNotice(justCreated) {
  return h('div', { class: 'stack', 'data-secret-notice': 'true' },
    h('p', { class: 'small', 'data-secret-save': 'true' }, 'Save this secret now, in the file named below. Never paste it into a chat.'),
    h('p', { class: 'small muted', 'data-secret-once': 'true' }, 'It is shown once and this page does not keep it.'),
    justCreated ? h('p', { class: 'small muted', 'data-secret-later': 'true' },
      'You do not need to save this now. “Set up folder” on the agent’s card can issue a new secret later. If this agent will coordinate, give it the coordinator grant on the project’s Agents page first.') : null);
}

function secretLinesBlock(payload, secretValue, os, { noproxy = false, bridge = true, certFirst = false } = {}) {
  const meta = PAYLOAD_META.get(payload) || {};
  const address = meta.bridgeServer || payload.server;
  const fingerprint = (meta.certificate && meta.certificate.sha256) || null;
  const posix = setupText.osKind(os) === 'posix';
  const includeCert = Boolean(meta.certificate) && !bridge;
  // A custom certificate needs the profile path on the agent's computer. The
  // local writer turns the staged header into the complete curlrc there.
  const lines = includeCert ? setupText.headerLine(secretValue) + '\n'
    : setupText.credentialFileLines(address, fingerprint, secretValue, { noproxy });
  const final = setupText.osSecretFile(payload.secretFile, os);
  const file = includeCert ? final + '.pending' : final;
  const nextRewriteNotice = certFirst
    ? `Click Next for “${SCREEN_TITLES['cert-save']}”, then “${SCREEN_TITLES['cert-move']}” and “${SCREEN_TITLES.rewrite}”. The last step creates ${final} with the certificate’s full path.`
    : `Click Next for “${SCREEN_TITLES.rewrite}” to create ${final} with the certificate’s full path.`;
  return h('div', { class: 'stack', 'data-secret-lines': 'true' },
    includeCert && posix ? h('div', { class: 'stack' },
      h('p', { class: 'small' }, 'Run this first to create the private pending file.'),
      commandLine(setupText.preparePendingCredential(payload.secretFile), 'prepare pending file command')) : null,
    h('p', { class: 'small' }, `Open ${osWords(os).editor}, paste these lines, and save them as the file below${posix ? '' : ' (Save as type: All files)'}. They are shown only now.`),
    h('div', { class: 'copy-row' }, h('pre', { class: 'json secret', 'data-secret-file-text': 'true' }, lines),
      copyButton('Copy', lines, { ariaLabel: 'Copy the credential file text with the secret', what: 'Credential file text' })),
    commandLine(file, 'file name'),
    includeCert ? h('p', { class: 'small', 'data-cert-rewrite-next': 'true' }, nextRewriteNotice) : null,
    more(h('p', { class: 'small muted' }, includeCert
      ? 'The command on the next screen reads the pending header and removes the pending file after creating the curlrc. Keep the file name exactly, with no .txt at the end. Never put the secret in the agent’s folder, a commit or a command line.'
      : 'The first lines tell Orchestra Bridge which server to use (and which certificate to expect); the last line is the secret. Keep the file name exactly, with no .txt at the end. Never put the secret in the agent’s folder, a commit or a command line.')));
}

// The "Save your secret" screen without a secret in hand: one line saying why, and the issue
// button right there (kittrial-5bb.348). A new secret replaces this with secretLinesBlock at once.
function issueBlock(ctx, agent, payload, wizard) {
  const block = h('div', { class: 'stack', 'data-secret-missing': 'true' });
  if (agent.scopes === null || (agent.scopes_source === 'inferred' && agent.owner !== (ctx.me && ctx.me.id))) {
    // Nothing says what the agent may do, so the server refuses a plain renewal: the choice is on its card.
    block.append(h('p', { class: 'small', role: 'status', 'data-scopes-needed': 'true' },
      'The secret is shown only once, when it is issued, and a new one cannot be issued here: choose under “What it may do” on the agent’s card.'));
    return block;
  }
  const working = credentialsOf(agent).filter(works).length;
  const issue = h('button', { type: 'button', class: 'primary', 'data-action': 'issue-secret', onclick: async () => {
    wizard.clearError();
    const ok = await confirmDialog({
      title: 'Issue a new secret?',
      body: `A new credential is created for ${agent.name || agent.display_name} and its secret is shown once. ${agent.scopes_source === 'inferred' ? `These scopes are inferred from working credentials and are not confirmed. Issuing this secret confirms them as this agent’s stored scopes${scopeList(agent.scopes)}.` : Array.isArray(agent.scopes) ? `It carries what the agent has now${scopeList(agent.scopes)}.` : 'This older service does not report the agent’s scopes. Check the new credential’s scopes before using it.'} The agent's current credential keeps working until you revoke it.`,
      confirmLabel: 'Issue new secret',
    });
    if (!ok) return;
    const result = await act(issue, () => ctx.api.issueAgentCredential(agent.id), { success: 'New secret issued', onError: wizard.showError });
    if (!result) return;
    const credential = result.credential || {};
    if (!credential.secret) {
      wizard.showError(new Error('The new credential was created, but its secret cannot be shown again (secrets are shown only once). Issue another one and revoke this one.'));
      return;
    }
    wizard.secretIssued(credential.secret, credential, agent);
  } }, 'Issue a new secret');
  block.append(
    h('p', { class: 'small', 'data-secret-note': 'true' }, 'This page cannot show the secret again. Issuing adds a NEW credential; the others keep working until revoked.'),
    h('p', { class: 'small muted', 'data-secret-reuse': 'true' },
      'If the folder already has its credential file, the agent keeps using it.', working ? ` It has ${working} working ${working === 1 ? 'credential' : 'credentials'} now.` : ''),
    h('div', { class: 'copy-row' }, issue));
  return block;
}

// A wizard with a secret in hand is never replaced: true when the set-up asked for was refused, or its own new secret
// was put in the queue. The toast is drawn inside the open dialog, so it is seen.
function shownSecretStays(ctx, source, options = {}) {
  if (![...activeSetupWizards].some((wizard) => wizard.state.secretValue)) return false;
  const name = (source && source.agent && (source.agent.display_name || source.agent.name)) || 'another agent';
  if (options.secret) {
    waitingSecrets.push({ ctx, source, options, owner: routeOwner(ctx) });
    toast(`The new secret for ${name} is shown when you close this one.`, 'crit');
  } else toast(`Save the secret shown here first. The set-up for ${name} was not opened: open it again after you close this one.`, 'crit');
  return true;
}

function setupDialog(ctx, source, { secret = null, certificate = null, created = false, issued = null } = {}) {
  if (shownSecretStays(ctx, source, arguments[2])) return null;
  closeOpenWizards();
  let payload = setupText.secretlessPayload(source, location.origin);
  const hasCertificate = Boolean(certificate);
  const files = () => [['agent.json', setupText.agentJson(payload)], ['AGENT.md', setupText.agentGuide(payload, { hasCertificate, bridge: state.runs !== 'none', noproxy: state.noproxy, wokenExternally: state.runs === 'none' && state.wokenExternally })]];
  const folder = payload.workingDirectory;
  // The address the extension must use is the one this page is connected to, not the configured
  // public address, which may be a name that does not resolve from this person's network.
  const bridgeServer = location.origin;
  PAYLOAD_META.set(payload, { certificate, bridgeServer });
  const agent = (source && source.agent) || {};
  const saved = readWizardStorage();
  const same = saved && saved.agentId === payload.agentId ? saved : null;
  const hasKnownStoredRuns = Boolean(same && setupText.RUNS_IN.includes(same.runs));
  const legacyNonBridge = Boolean(same && same.runs == null && same.bridge === false);
  const storedRuns = setupText.runsFromStored(same);
  const routeKnown = hasKnownStoredRuns
    ? (storedRuns !== 'bridge' || same.routeChosen === true)
    : legacyNonBridge;
  const pastCertSteps = Boolean(same && ['rewrite', 'test', 'files', 'vscode', 'resume'].includes(same.screen));
  const state = {
    os: (same && same.os) || setupText.detectOs(),
    runs: storedRuns,
    bridge: storedRuns === 'bridge',
    routeKnown,
    createOrder: Boolean(created || (same && same.createOrder === true)),
    noproxy: Boolean(same && same.noproxy),
    wokenExternally: Boolean(same && same.wokenExternally),
    role: (same && setupText.BRIDGE_ROLES.includes(same.role) && same.role) || (agent.role === 'reviewer' ? 'reviewer' : 'worker'),
    coordinatorProject: null,
    screen: 'system',
    checkStep: { startedAt: Date.now() },
    checkVerified: false,
    // The fresh secret, while this dialog is open: never stored, never put anywhere but the
    // "Save your secret" screen. Straight after creation it is the dialog's own.
    secretValue: secret,
    createdHere: created,
    issued,
  };
  if (!setupText.OS_CHOICES.some(([v]) => v === state.os)) state.os = 'windows';
  const prompt = setupText.setupPrompt(payload, { role: state.role, certificate, bridgeServer, bridge: state.runs !== 'none', noproxy: state.noproxy, wokenExternally: state.runs === 'none' && state.wokenExternally });
  const plan = () => setupText.screenPlan({ bridge: state.bridge, vscode: state.runs !== 'none', os: state.os, hasCertificate, noproxy: state.noproxy, certAfterSecret: state.createOrder });
  const needsRouteChoice = () => hasCertificate && Boolean(state.secretValue) && !state.routeKnown;
  if (state.secretValue) {
    if (!created && pastCertSteps) state.createOrder = false;
    // A fresh secret exists only while this dialog is open: open where it is saved (Back reaches the
    // system and role screens), never two clicks away from it.
    state.screen = 'secret';
  } else if (same) {
    const wanted = same.screen || oldStepScreen(same.step, state.bridge, state.runs !== 'none');
    if (wanted && plan().includes(wanted)) state.screen = wanted;
  }

  const dialog = h('dialog', { class: 'dialog-wide', 'aria-labelledby': 'setup-title', 'data-setup-wizard': 'true' });
  const progress = h('span', { class: 'chip accent', 'data-wizard-progress': 'true' });
  const title = h('h2', { id: 'setup-title' });
  const screenNode = h('div', { class: 'stack', 'data-wizard-screen': '' });
  const errorLine = h('p', { class: 'small error-text', role: 'alert', 'data-wizard-error': 'true', hidden: true });
  const checkStatus = h('p', { class: 'small banner', role: 'status', 'data-wizard-check-status': 'true', 'data-check-state': 'idle', hidden: true });
  const idleWarningBanner = h('div', { class: 'small banner warn copy-row', role: 'status', 'data-wizard-idle-warning': 'true', hidden: true });
  const onlineStatus = h('p', { class: 'small banner', role: 'status', 'data-online-status': 'true', 'data-online-state': 'waiting' },
    `Waiting for ${payload.name} to connect from VS Code or curl…`);

  // Every error raised while the wizard is open is shown HERE, on the current screen, in full
  // (describe() and the request id), never behind the modal (kittrial-5bb.348).
  const wizard = {
    showError(error) {
      const parts = [describe(error) || (error && error.message) || 'Request failed.'];
      if (error && error.requestId) parts.push(h('span', { class: 'mono' }, ' (request ' + error.requestId + ')'));
      errorLine.replaceChildren(...parts);   // never a null child: a browser shows it as "null"
      errorLine.hidden = false;
      return true;   // handled: act() shows no toast and does not rethrow
    },
    clearError() { errorLine.hidden = true; errorLine.replaceChildren(); },
    secretIssued(value, credential, owner) {
      state.secretValue = value;
      state.issued = { credential, agent: owner };
      render();
    },
  };

  const backBtn = h('button', { type: 'button', 'data-action': 'wizard-back', onclick: () => go(-1) }, 'Back');
  const skipBtn = h('button', { type: 'button', 'data-action': 'skip-check', hidden: true, onclick: () => { state.checkVerified = true; go(1); } }, 'Continue without checking');
  const nextBtn = h('button', { type: 'button', class: 'primary', 'data-action': 'wizard-next', onclick: () => next() }, 'Next');
  const doneBtn = h('button', { type: 'button', 'data-action': 'wizard-done', onclick: () => finish() }, 'Done');

  dialog.append(
    h('div', { class: 'dialog-body' },
      h('div', { class: 'copy-row' }, progress, payload.agentId ? idBadge(payload.agentId, { what: 'Agent ID' }) : null), title, idleWarningBanner,
      // kittrial-5bb.360: an address that may not go into a command is never used in one.
      payload.serverRefused ? h('p', { class: 'small error-text', role: 'alert', 'data-server-refused': 'true' },
        'This server’s address cannot be used in a command, so the commands show <ORCHESTRA_SERVER_URL>: ask whoever runs the server to correct its public_url.') : null,
      screenNode, errorLine, checkStatus),
    h('div', { class: 'dialog-foot' }, skipBtn, backBtn, nextBtn, doneBtn));

  // ---- the screens -------------------------------------------------------------------------
  const projectsById = new Map(((ctx && ctx.projects) || []).filter((p) => p && typeof p.id === 'string').map((p) => [p.id, p]));
  const projectLabel = (pid) => {
    const found = projectsById.get(pid);
    return (found && typeof found.name === 'string' && found.name.trim()) ? found.name : pid;
  };
  const grantRow = h('div', { class: 'copy-row', 'data-coordinator-grant-row': 'true', hidden: true });
  function syncGrantRow() {
    const grantable = payload.coordinateGrantableProjects || [];
    const pid = state.coordinatorProject;
    if (!pid || !grantable.includes(pid)) {
      grantRow.hidden = true;
      grantRow.replaceChildren();
      return;
    }
    const btn = h('button', {
      type: 'button',
      class: 'primary',
      'data-action': 'grant-coordinator',
      'data-project': pid,
      disabled: Boolean(state.grantingCoordinator),
      onclick: () => grantCoordinatorRole(pid, btn),
    }, 'Make coordinator of ' + projectLabel(pid));
    grantRow.replaceChildren(btn);
    grantRow.hidden = false;
  }
  function choice(name, value, label, checked, onchange) {
    const input = h('input', { type: 'radio', name, value, checked, onchange: (event) => {
      if (typeof input.focus === 'function') input.focus();
      onchange(event);
    } });
    return h('label', { class: 'small', 'data-choice': name + ':' + value }, input, ' ', label);
  }
  const screens = {
    system: () => [
      h('p', { class: 'small' }, 'What does this agent run in? Also choose this computer’s system.'),
      h('div', { class: 'copy-row', 'data-os-choice': 'true' }, setupText.OS_CHOICES.map(([value, label]) =>
        choice('setup-os', value, label, state.os === value, () => { state.os = value; persist(); showProgress(); }))),
      h('div', { class: 'copy-row', 'data-bridge-choice': 'true' },
        ...RUNS_CHOICES.map(([value, runs, label]) => choice('setup-bridge', value, label, state.runs === runs, () => {
          state.runs = runs; state.bridge = runs === 'bridge'; state.routeKnown = true; persist(); showProgress(); }))),
      h('label', { class: 'small' }, h('input', { type: 'checkbox', 'data-noproxy-choice': 'true', checked: state.noproxy,
        onchange: (event) => { state.noproxy = event.target.checked; persist(); showProgress(); } }),
      ' Bypass a command-line proxy for this Orchestra server only (optional).'),
      h('label', { class: 'small', 'data-woken-externally-row': 'true', hidden: state.runs !== 'none' },
        h('input', { type: 'checkbox', 'data-woken-externally-choice': 'true', checked: state.wokenExternally,
          onchange: (event) => { state.wokenExternally = event.target.checked; persist(); showProgress(); } }),
        ' Something else wakes this agent (Orchestra Bridge, the kit’s tools/wake, or the harness’s scheduler).'),
      h('p', { class: 'small', 'data-no-bridge-watch': 'true', hidden: state.runs !== 'none' },
        state.wokenExternally
          ? 'AGENT.md omits the background watch loop because an external waker triggers each turn.'
          : 'Without the Bridge, keep the background watch in AGENT.md running to receive work.'),
      setupText.osKind(state.os) === 'windows'
        ? h('p', { class: 'small muted', 'data-windows-policy': 'true' }, 'On Windows, if VS Code terminals hang or the agent gets no command output, see “Windows: VS Code terminals hang or show no output” in docs/ONBOARDING.md.')
        : null,
      more(h('p', { class: 'small muted' }, 'To see the version: in VS Code open Extensions (Ctrl+Shift+X) and find Orchestra Bridge. With 0.14 or later its own “Orchestra Bridge: Set up” checks the certificate, tests the connection and writes the agent’s files, so this wizard skips those screens.')),
    ],
    // kittrial-5bb.387: an agent holding an effective coordinator grant is set up as a coordinator: its
    // AGENT.md is the coordinator's and the prompt names the extension's coordinator role. Nothing is
    // saved as its role on Orchestra (a worker/reviewer setting), so there is nothing to choose here.
    role: () => setupText.coordinating(payload) ? [
      h('p', { class: 'small', 'data-role-coordinator': 'true' },
        `${payload.name} holds the coordinator grant for ${payload.coordinates.map(projectLabel).join(', ')}: it is set up as a coordinator. Its AGENT.md tells it to handle what waits on the coordinator and never to claim a worker task; in VS Code choose the coordinator role.`),
      more(h('p', { class: 'small muted' }, 'The grant is given here or on the project’s Agents page, and removed on the project’s Agents page. Without a grant that has effect, this screen offers worker and reviewer (and coordinator when you may grant it), and AGENT.md is the worker’s.')),
    ] : (() => {
      const grantable = payload.coordinateGrantableProjects || [];
      syncGrantRow();
      return [
        h('p', { class: 'small' }, 'Most agents work on tasks. A reviewer is also offered other people’s deliveries to review.'),
        grantable.length === 0 ? h('p', { class: 'small', 'data-role-coordinator-help': 'true' },
          "To set this agent up as a project's coordinator, give it the coordinator grant on that project's Agents page first, then open this set-up again. The agent's owner must also be a member of that project, or this set-up still writes the worker's files.") : null,
        h('div', { class: 'copy-row', 'data-role-choice': 'true' },
          choice('setup-role', 'worker', 'Works on tasks', !state.coordinatorProject && state.role === 'worker', () => selectRole('worker')),
          choice('setup-role', 'reviewer', 'Reviews deliveries', !state.coordinatorProject && state.role === 'reviewer', () => selectRole('reviewer')),
          ...grantable.map((pid) => choice('setup-role', 'coordinator:' + pid, 'Coordinator of ' + projectLabel(pid), state.coordinatorProject === pid, () => selectCoordinatorProject(pid)))),
        grantRow,
        more(h('p', { class: 'small muted' }, `This is saved as ${payload.name}’s role on Orchestra. A worker keeps the “Deliver and review” scope, which it needs to deliver its own work; only the reviewer role adds other people’s deliveries to its list.`)),
      ];
    })(),
    'cert-save': () => [
      h('p', { class: 'small' }, 'This server has its own certificate. Save it; the next screen moves it into place.'),
      h('div', { class: 'copy-row' }, h('button', { type: 'button', class: 'primary', 'data-action': 'save-certificate',
        onclick: () => saveCertificate(certificate, payload.certificateFile) }, 'Save certificate')),
      more(...fingerprintNotes(certificate)),
    ],
    'cert-move': () => {
      const move = setupText.certificateMoveCommands(payload.certificateFile);
      const posix = setupText.osKind(state.os) === 'posix';
      return [
        h('p', { class: 'small' }, `Run this in ${osWords(state.os).shell}. It moves the saved certificate from Downloads into your user profile.`),
        commandLine(posix ? move.posix : move.powershell, 'certificate move command'),
        more(h('p', { class: 'small muted' }, move.note)),
      ];
    },
    secret: () => {
      const secretBlock = () => secretLinesBlock(payload, state.secretValue, state.os, { noproxy: state.noproxy, bridge: state.bridge, certFirst: state.createOrder });
      const secretBody = h('div', { class: 'stack', 'data-secret-body': 'true' });
      return [
        state.secretValue ? secretNotice(state.createdHere && !state.issued) : null,
        needsRouteChoice()
          ? h('div', { class: 'stack' },
              h('div', { class: 'stack', 'data-connection-choice': 'true' },
                h('p', { class: 'small' }, 'How does this agent connect?'),
                h('div', { class: 'copy-row' },
                  ...RUNS_CHOICES.map(([, runs, label]) => choice('secret-connect', runs, label, false, () => {
                    state.runs = runs;
                    state.bridge = runs === 'bridge';
                    state.routeKnown = true;
                    checkStatus.hidden = true;
                    checkStatus.textContent = '';
                    persist();
                    const list = plan();
                    const index = list.indexOf(state.screen);
                    showProgress();
                    backBtn.hidden = index === 0;
                    nextBtn.hidden = index === list.length - 1;
                    doneBtn.className = index === list.length - 1 ? 'primary' : '';
                    secretBody.replaceChildren(secretBlock());
                  })))),
              secretBody)
          : (state.secretValue
            ? secretBlock()
            : issueBlock(ctx, agent, payload, wizard)),
        state.issued ? more(h('p', { class: 'small', 'data-scopes': ((state.issued.credential && state.issued.credential.scopes) || []).join(' ') },
          'This credential carries' + (scopeList(state.issued.credential && state.issued.credential.scopes) || ': nothing beyond reading') + '.')) : null,
        state.issued ? olderCredentials(ctx, state.issued.agent, state.issued.credential && state.issued.credential.id) : null,
      ];
    },
    restrict: () => [
      h('p', { class: 'small' }, 'Run this in a terminal, so that only you can read the file.'),
      commandLine(setupText.testCommands(payload).posixChmod, 'chmod command'),
    ],
    rewrite: () => {
      try {
        const meta = PAYLOAD_META.get(payload) || {};
        const server = meta.bridgeServer || payload.server;
        const comments = setupText.credentialCommentLines(server, (certificate && certificate.sha256) || null);
        const options = { hasCertificate, noproxy: state.noproxy, server };
        const rewrite = setupText.credentialFileCommand(payload.secretFile, comments,
          { ...options, certFile: payload.certificateFile, fromPending: hasCertificate });
        const posix = setupText.osKind(state.os) === 'posix';
        const body = hasCertificate ? null : setupText.credentialFileBody(null, payload.certificateFile, { ...options, windows: !posix }).trimEnd();
        return [
          h('p', { class: 'small' }, hasCertificate
            ? `Run this in ${osWords(state.os).shell} to write the credential file with the certificate’s full path on this computer.`
            : `Run this in ${osWords(state.os).shell} to update the credential file for the choices you made.`),
          h('p', { class: 'small', 'data-noproxy-rewrite-notice': 'true' }, setupText.NOPROXY_REWRITE_NOTICE),
          commandLine(posix ? rewrite.posix : rewrite.powershell, 'rewrite command'),
          hasCertificate
            ? more(h('p', { class: 'small muted' }, 'The command removes the pending file after saving the curlrc. Running it again keeps the same credential and updates the certificate path from this computer’s profile.'))
            : more(h('p', { class: 'small muted' }, 'Running the command twice leaves the same content.'), h('pre', { class: 'json' }, body)),
        ];
      } catch (error) {
        return [h('p', { class: 'small error-text', role: 'alert', 'data-rewrite-error': 'true' },
          'Could not prepare the credential rewrite. ' + ((error && error.message) || 'Check the server address and try again.'))];
      }
    },
    test: () => {
      const posix = setupText.osKind(state.os) === 'posix';
      const check = setupText.checkCommands(payload, { hasCertificate });
      const plain = setupText.testCommands(payload);
      return [
        h('p', { class: 'small' }, `Paste this into ${osWords(state.os).shell} and press Enter (pasting waits for Enter to run). It checks the file, calls Orchestra, and prints the agent’s details.`),
        commandLine(posix ? check.posix : check.powershell, 'self-check command'),
        more(h('p', { class: 'small muted' }, 'The plain test, without the checks:'),
          h('code', { class: 'path' }, posix ? plain.posix : plain.powershell),
          ...Object.entries(CURL_ERROR_LINES).map(([code, text]) => h('p', { class: 'small muted', 'data-curl-error': code }, text))),
      ];
    },
    files: () => [
      h('p', { class: 'small' }, 'Pick the agent’s folder. Two small files are written there; neither holds the secret.'),
      saveFilesRow(),
      more(h('p', { class: 'small muted' }, 'It writes .orchestra/agent.json and .orchestra/AGENT.md and adds .orchestra/ to an existing .gitignore. Or paste this prompt into the agent’s own chat, opened in its folder; it does the same and puts the server address into your credential file:'),
        h('div', { class: 'copy-row' }, copyButton(SETUP_PROMPT_LABEL, () => setupText.setupPrompt(payload, { role: state.role, certificate, bridgeServer, bridge: state.runs !== 'none', noproxy: state.noproxy, wokenExternally: state.runs === 'none' && state.wokenExternally }), { what: 'Setup prompt' })),
        fileBlock(setupText.CONFIG_PATH, files()[0][1], folder, setupText.CONFIG_PATH),
        fileBlock(setupText.GUIDE_PATH, files()[1][1], folder, setupText.GUIDE_PATH)),
    ],
    vscode: () => [
      h('p', { class: 'small' }, folder ? 'Open this folder in VS Code (File > Open Folder), then run the command below (' : 'Open the agent’s folder in VS Code (File > Open Folder), then run the command below (',
        h('kbd', null, osWords(state.os).palette), ').'),
      folder ? commandLine(folder, 'folder path') : null,
      // kittrial-5bb.545: on the Bridge path, the proxy exclusion comes before Set up, for the host this page uses.
      state.bridge ? h('p', { class: 'small', 'data-bridge-no-proxy': 'true' }, setupText.bridgeNoProxySentence(bridgeServer)) : null,
      commandLine('Orchestra Bridge: Set up', 'VS Code command'),
      more(h('p', { class: 'small muted' }, 'It chooses this agent from your credential file, confirms the server, trusts the certificate by its fingerprint, tests the connection, writes .orchestra/agent.json and .orchestra/AGENT.md and turns watching on. Next checks that the agent reached Orchestra.'),
        hasCertificate ? fingerprintNotes(certificate) : null,
        !state.bridge && hasCertificate ? h('p', { class: 'small muted', 'data-bridge-cafile': 'true' },
          'With an extension before 0.14, run “Orchestra Bridge: Check now” and compare the fingerprint, or set orchestraBridge.caFile to ',
          h('code', null, setupText.osCertificateFile(payload.certificateFile, state.os)),
          '. Never install the certificate in the system certificate store, start VS Code with --use-system-ca, or set NODE_EXTRA_CA_CERTS.') : null),
    ],
    // Orchestra Bridge 0.14 or later starts the agent with its own prompt, so the Bridge path shows
    // no prompt to paste; the older path keeps it (kittrial-5bb.364, James at the office).
    resume: () => [
      ...(state.bridge
        ? [h('p', { class: 'small', 'data-bridge-prompt': 'true' }, 'Orchestra Bridge starts the agent with its own prompt: nothing needs pasting here.')]
        : [h('p', { class: 'small' }, state.runs === 'none' ? 'Paste this into the agent’s chat (its terminal session or window). It is a prompt, never the secret.' : 'Paste this into the agent’s chat in VS Code. It is a prompt, never the secret.'),
          commandLine(setupText.resumePrompt(payload.name), 'resume prompt')]),
      h('p', { class: 'small muted', 'data-waiting-count': 'true' }, setupText.WAITING_COUNT_SENTENCE),
      onlineStatus,
      state.runs === 'none' ? null : more(h('p', { class: 'small muted', 'data-screen-reader-tip': 'true' }, 'If VS Code makes sounds while the agent works, click the screen reader button in the bottom right of VS Code to switch it off.')),
    ],
  };

  // The one button of the "Save the agent's files" screen, with the agent's recorded folder path
  // printed BESIDE it (kittrial-5bb.348), so the person picks the right folder.
  function saveFilesRow() {
    if (!canSaveToFolder()) {
      return h('p', { class: 'small muted', role: 'note' }, 'Saving directly needs Edge or Chrome on an https or localhost address: use “More about this” below.');
    }
    const saveStatus = h('p', { class: 'small', role: 'status', 'data-save-status': 'true', hidden: true });
    const button = h('button', { type: 'button', class: 'primary', 'data-action': 'save-files', onclick: async () => {
      wizard.clearError();
      button.disabled = true;
      try {
        const result = await saveSetupFiles(files());
        if (!result.cancelled) {
          saveStatus.textContent = `Saved in ${result.folder}: ${result.written.join(', ')}.`;
          saveStatus.hidden = false;
        }
      } catch (error) {
        wizard.showError(error && (error.name === 'NotAllowedError' || error.name === 'SecurityError')
          ? new Error('The browser did not allow writing to that folder. Choose a folder you can write to, or use “More about this” below.')
          : new Error('Could not save the files (' + ((error && error.message) || 'unknown error') + '). Use “More about this” below instead.'));
      } finally { button.disabled = false; }
    } }, 'Save to agent folder…');
    return h('div', { class: 'stack' },
      h('div', { class: 'copy-row', 'data-folder-beside': 'true' },
        folder ? h('span', { class: 'small muted', 'data-step-label': 'copy-folder' }, '1. Copy the folder path') : null,
        folder ? h('code', { class: 'path', 'data-folder-path': folder }, folder) : h('span', { class: 'small muted' }, 'the agent’s folder'),
        folder ? copyButton('Copy', folder, { ariaLabel: 'Copy the agent folder path', what: 'Folder path' }) : null,
        folder ? h('span', { class: 'small muted', 'data-step-label': 'save-folder' }, '2.') : null,
        button),
      saveStatus);
  }

  async function saveRole(role) {
    state.role = role;
    if (dialog.wizard) {
      dialog.wizard.prompt = setupText.setupPrompt(payload, { role: state.role, certificate, bridgeServer, bridge: state.runs !== 'none', noproxy: state.noproxy, wokenExternally: state.runs === 'none' && state.wokenExternally });
    }
    persist();
    wizard.clearError();
    if (ctx && ctx.api && typeof ctx.api.updateAgent === 'function' && payload.agentId) {
      try { await ctx.api.updateAgent(payload.agentId, { role }); }
      catch (error) { wizard.showError(error); }
    }
  }

  async function selectRole(role) {
    state.coordinatorProject = null;
    state.rereadFailedProject = null;
    checkStatus.hidden = true;
    checkStatus.textContent = '';
    syncGrantRow();
    await saveRole(role);
  }

  function selectCoordinatorProject(pid) {
    state.coordinatorProject = pid;
    state.rereadFailedProject = null;
    wizard.clearError();
    checkStatus.hidden = true;
    checkStatus.textContent = '';
    syncGrantRow();
  }

  async function grantCoordinatorRole(pid, btn) {
    if (state.grantingCoordinator) return;
    state.rereadFailedProject = null;
    wizard.clearError();
    checkStatus.hidden = true;
    checkStatus.textContent = '';
    if (!ctx || !ctx.api || typeof ctx.api.grantCoordinator !== 'function' || !payload.agentId) return;
    state.grantingCoordinator = true;
    if (btn) btn.disabled = true;
    let fresh;
    try {
      await ctx.api.grantCoordinator(pid, payload.agentId);
      try {
        fresh = await ctx.api.agent(payload.agentId);
      } catch (rereadError) {
        state.rereadFailedProject = pid;
        const wrapped = new Error(`The coordinator grant for ${projectLabel(pid)} may be saved, but re-reading ${payload.name} failed. Re-open this set-up to re-read before retrying.`);
        if (rereadError && rereadError.requestId) wrapped.requestId = rereadError.requestId;
        wizard.showError(wrapped);
        return;
      }
    } catch (error) {
      wizard.showError(error);
      return;
    } finally {
      state.grantingCoordinator = false;
      if (btn) btn.disabled = false;
      if (grantRow.firstChild) grantRow.firstChild.disabled = false;
    }
    const freshAgent = (fresh && fresh.agent) || fresh || {};
    Object.assign(agent, freshAgent);
    payload = setupText.secretlessPayload({ ...(source || {}), agent }, location.origin);
    PAYLOAD_META.set(payload, { certificate, bridgeServer });
    // Candidate 1112a: files() reads the current payload (kittrial-5bb.559), so the re-read agent's
    // agent.json and AGENT.md follow from the reassignment above; nothing to patch in place.
    if (dialog.wizard) {
      dialog.wizard.prompt = setupText.setupPrompt(payload, { role: state.role, certificate, bridgeServer, bridge: state.runs !== 'none', noproxy: state.noproxy, wokenExternally: state.runs === 'none' && state.wokenExternally });
    }
    if (!payload.coordinates.includes(pid)) {
      if (!(payload.coordinateGrantableProjects || []).includes(pid)) {
        state.coordinatorProject = null;
        render();
        wizard.showError(new Error(`This set-up cannot tell whether ${payload.name} holds a coordinator grant for ${projectLabel(pid)}. Check the project's Agents page.`));
      } else {
        syncGrantRow();
        wizard.showError(new Error(`${payload.name} does not hold an active coordinator grant for ${projectLabel(pid)}.`));
      }
      return;
    }
    state.coordinatorProject = null;
    render();
  }

  // ---- moving between screens ----------------------------------------------------------------
  function persist() {
    touchKeepAlive();
    writeWizardStorage({ agentId: payload.agentId, screen: state.screen, bridge: state.bridge, runs: state.runs, routeChosen: state.routeKnown, createOrder: state.createOrder, os: state.os, role: state.role, noproxy: state.noproxy, wokenExternally: state.wokenExternally });
  }

  // The badge counts the screens of the chosen path; the heading below it is the screen's one title
  // (no title said twice). A choice on the first screen changes the count without rebuilding the
  // screen, so the keyboard focus stays on the choice.
  function showProgress() {
    const list = plan();
    progress.textContent = `Step ${list.indexOf(state.screen) + 1} of ${list.length}`;
    const wokenRow = [...screenNode.querySelectorAll('label')].find((l) => l.getAttribute('data-woken-externally-row') === 'true');
    if (wokenRow) wokenRow.hidden = state.runs !== 'none';
    const watchHint = [...screenNode.querySelectorAll('p')].find((p) => p.getAttribute('data-no-bridge-watch') === 'true');
    if (watchHint) {
      watchHint.hidden = state.runs !== 'none';
      watchHint.textContent = state.wokenExternally
        ? 'AGENT.md omits the background watch loop because an external waker triggers each turn.'
        : 'Without the Bridge, keep the background watch in AGENT.md running to receive work.';
    }
  }

  function render() {
    const list = plan();
    if (!list.includes(state.screen)) state.screen = list[0];
    const index = list.indexOf(state.screen);
    dialog.setAttribute('data-active-screen', state.screen);
    showProgress();
    title.textContent = SCREEN_TITLES[state.screen];
    screenNode.setAttribute('data-wizard-screen', state.screen);
    // A browser inserts the text "null" for a null child: the screens leave out what does not apply.
    screenNode.replaceChildren(...screens[state.screen]().filter((node) => node !== null && node !== undefined && node !== false));
    backBtn.hidden = index === 0;
    nextBtn.hidden = index === list.length - 1;
    doneBtn.className = index === list.length - 1 ? 'primary' : '';
    syncPoll();
  }

  function go(delta) {
    const list = plan();
    const index = Math.max(0, Math.min(list.length - 1, list.indexOf(state.screen) + delta));
    state.screen = list[index];
    state.checkStep = { startedAt: Date.now() };
    state.checkVerified = false;
    wizard.clearError();
    checkStatus.hidden = true;
    skipBtn.hidden = true;
    persist();
    render();
  }

  async function next() {
    if (state.screen === 'secret' && needsRouteChoice()) {
      checkStatus.setAttribute('data-check-state', 'failed');
      checkStatus.textContent = 'Choose how this agent connects first.';
      checkStatus.hidden = false;
      skipBtn.hidden = true;
      return false;
    }
    if (state.screen === 'role' && state.coordinatorProject && !setupText.coordinating(payload)) {
      checkStatus.setAttribute('data-check-state', 'failed');
      checkStatus.textContent = state.rereadFailedProject === state.coordinatorProject
        ? `The coordinator grant for ${projectLabel(state.coordinatorProject)} may be saved, but re-reading ${payload.name} failed. Re-open this set-up to re-read, or choose another role before continuing.`
        : `Click “Make coordinator of ${projectLabel(state.coordinatorProject)}” first, or choose another role before continuing.`;
      checkStatus.hidden = false;
      skipBtn.hidden = true;
      return false;
    }
    if (CHECKED_SCREENS.includes(state.screen) && !state.checkVerified) {
      const step = state.checkStep;
      if (!(await runCheck()) || !checkIsCurrent(step)) return false;
    }
    go(1);
    return true;
  }

  const owner = routeOwner(ctx);
  let disposed = false;
  const entry = { dispose, state };
  const onHashChange = () => {
    if (!owner.isCurrent()) dispose();
  };
  function dispose() {
    if (disposed) return;
    disposed = true;
    activeSetupWizards.delete(entry);
    state.secretValue = null;
    stopPoll();
    stopKeepAlive();
    if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
      window.removeEventListener('hashchange', onHashChange);
    }
    screenNode.replaceChildren();
    if (dialog.open) {
      try { dialog.close(); } catch { /* ignore */ }
    }
    dialog.remove();
    showWaitingSecret();
  }

  function finish() {
    if (state.screen === 'resume' && state.createOrder) {
      state.createOrder = false;
      persist();
    }
    const goAgents = dialog.pageMode && ctx && typeof ctx.go === 'function';
    dispose();
    if (goAgents) ctx.go('/agents');
  }

  // ---- the check before Next (.329): the agent reached Orchestra during this screen ----------
  let baselineLastSeen = agent.last_seen_at || null;
  function isNewerThanStart(lastSeen) {
    if (!lastSeen) return false;
    const seenStr = String(lastSeen);
    if (baselineLastSeen && seenStr === String(baselineLastSeen)) return false;
    const seenMs = Date.parse(seenStr);
    if (Number.isNaN(seenMs) || seenMs < state.checkStep.startedAt) return false;
    if (baselineLastSeen) {
      const baseMs = Date.parse(String(baselineLastSeen));
      if (!Number.isNaN(baseMs) && seenMs <= baseMs) return false;
    }
    return true;
  }
  function checkIsCurrent(step) {
    return state.checkStep === step && !disposed && owner.isCurrent();
  }
  async function runCheck() {
    touchKeepAlive();
    const step = state.checkStep;
    let latest = null;
    if (ctx && ctx.api && typeof ctx.api.agent === 'function' && payload.agentId) {
      try { latest = await ctx.api.agent(payload.agentId); }
      catch (error) {
        if (checkIsCurrent(step)) wizard.showError(error);
        return false;
      }
    }
    if (!checkIsCurrent(step)) return false;
    const seen = latest && latest.last_seen_at ? String(latest.last_seen_at) : null;
    if (latest && latest.id === payload.agentId && isNewerThanStart(seen)) {
      state.checkVerified = true;
      checkStatus.hidden = true;
      skipBtn.hidden = true;
      return true;
    }
    const what = state.screen === 'test' ? 'Run the command above' : 'Run “Orchestra Bridge: Set up” in VS Code';
    checkStatus.textContent = `Orchestra has not seen ${payload.name} since this screen opened. ${what}, then click Next again.`;
    checkStatus.setAttribute('data-check-state', 'pending');
    checkStatus.hidden = false;
    skipBtn.hidden = false;
    return false;
  }

  // ---- the online line on the last screen: a 3-second check, only while it is open and visible -
  let pollTimer = null;
  let pollDone = false;
  const isVisible = () => typeof document === 'undefined' || document.visibilityState === undefined || document.visibilityState === 'visible';
  function stopPoll() { if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; } }
  async function pollOnce() {
    if (pollDone || state.screen !== 'resume' || !isVisible() || (!dialog.pageMode && !dialog.open)) { stopPoll(); return false; }
    if (!ctx || !ctx.api || typeof ctx.api.agent !== 'function' || !payload.agentId) return false;
    try {
      const latest = await ctx.api.agent(payload.agentId);
      // Online once the agent has been seen since the wizard opened: a last_seen_at that differs from
      // the one it had then (none at all counts), not only one newer than this screen.
      if (latest && latest.last_seen_at && (isNewerThanStart(latest.last_seen_at)
          || String(latest.last_seen_at) !== String(baselineLastSeen || ''))) {
        pollDone = true;
        stopPoll();
        onlineStatus.setAttribute('data-online-state', 'connected');
        onlineStatus.textContent = `Connected: ${payload.name} has reached Orchestra (last active ${latest.last_seen_at}).`;
        return true;
      }
    } catch { /* a transient error: the next poll tries again */ }
    return false;
  }
  function syncPoll() {
    if (pollDone || state.screen !== 'resume' || !isVisible() || (!dialog.pageMode && !dialog.open)) { stopPoll(); return; }
    if (pollTimer === null) { pollOnce(); pollTimer = setInterval(pollOnce, 3000); }
  }
  const onVisibilityChange = () => syncPoll();

  // ---- the keep-alive (.330): the session stays signed in while the wizard is open -----------
  let lastKeepAliveAt = 0;
  async function touchKeepAlive({ force = false } = {}) {
    const now = Date.now();
    if (!force && now - lastKeepAliveAt < 60000) return;
    lastKeepAliveAt = now;
    try {
      if (ctx && typeof ctx.keepSessionAlive === 'function') await ctx.keepSessionAlive();
      else if (ctx && ctx.api && typeof ctx.api.keepAlive === 'function') await ctx.api.keepAlive().catch(() => {});
      else if (ctx && ctx.api && typeof ctx.api.current === 'function') await ctx.api.current().catch(() => {});
    } catch { /* ignore */ }
  }
  function showIdleWarning(detail) {
    const raw = typeof detail === 'number' ? detail : (detail && detail.remainingSeconds);
    const secs = typeof raw === 'number' && raw > 0 ? raw : 120;
    const mins = Math.max(1, Math.round(secs / 60));
    idleWarningBanner.replaceChildren(
      h('span', null, `Your session will expire in about ${mins} min (${secs}s) from inactivity — continue set-up to stay signed in.`),
      h('button', { type: 'button', 'data-action': 'wizard-keep-alive', onclick: async () => { await touchKeepAlive({ force: true }); idleWarningBanner.hidden = true; } }, 'Keep session open'));
    idleWarningBanner.hidden = false;
  }
  const onIdleWarningEvent = (event) => showIdleWarning(event && event.detail);
  let keepAliveHandle = null;
  function stopKeepAlive() {
    if (keepAliveHandle && typeof keepAliveHandle.stop === 'function') { try { keepAliveHandle.stop(); } catch { /* ignore */ } }
    keepAliveHandle = null;
    if (typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
      document.removeEventListener(SESSION_IDLE_WARNING_EVENT, onIdleWarningEvent);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    }
  }

  activeSetupWizards.add(entry);
  dialog.addEventListener('close', () => { dispose(); });
  document.body.appendChild(dialog);
  dialog.showModal();
  if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    document.addEventListener(SESSION_IDLE_WARNING_EVENT, onIdleWarningEvent);
    document.addEventListener('visibilitychange', onVisibilityChange);
  }
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('hashchange', onHashChange);
  }
  if (ctx && ctx.api && typeof ctx.api.keepAliveWhileVisible === 'function') {
    keepAliveHandle = ctx.api.keepAliveWhileVisible({ ...((ctx && ctx.keepAliveOptions) || {}), onWarning: showIdleWarning });
  }
  if (!needsRouteChoice()) persist();
  else touchKeepAlive();
  render();
  dialog.wizard = {
    screen: () => state.screen,
    plan,
    show(screen) { if (plan().includes(screen)) { state.screen = screen; state.checkStep = { startedAt: Date.now() }; state.checkVerified = false; persist(); render(); } },
    next, back: () => go(-1), runCheck, pollOnce, stopPoll, stopKeepAlive, showError: wizard.showError,
    prompt,
  };
  return dialog;
}

// Standalone #/setup wizard view: resumes the active agent's setup wizard across reloads
// or session re-login using secretless sessionStorage state (kittrial-5bb.329 & .330).
// When no agent is specified in the URL or sessionStorage, asks which agent to set up
// without opening a modal on its own.
export async function setupWizardPage(ctx) {
  closeSetupWizard();
  const owner = routeOwner(ctx);
  const saved = readWizardStorage();
  const requestedId = (ctx.query && typeof ctx.query.get === 'function' && ctx.query.get('agent')) || (saved && saved.agentId) || null;
  let agent = null;
  if (requestedId) {
    try { agent = await ctx.api.agent(requestedId); } catch { agent = null; }
  }
  if (!owner.isCurrent()) return h('div', { class: 'stack' });
  if (!agent) {
    let items = [];
    try {
      const listed = ctx.api && typeof ctx.api.agents === 'function' ? await ctx.api.agents({ limit: 20 }) : null;
      items = (listed && listed.items) || [];
    } catch { items = []; }
    if (!owner.isCurrent()) return h('div', { class: 'stack' });
    if (items.length) {
      return h('div', { class: 'stack', 'data-view': 'agent-setup-chooser', 'data-agent-chooser': 'true' },
        pageHead({ title: 'Set up an agent', lede: 'Choose which agent to set up.' }),
        h('div', { class: 'panel' },
          h('div', { class: 'panel-body stack' },
            h('p', { class: 'small' }, 'Which agent do you want to set up?'),
            h('ul', { class: 'open-items' }, items.map((a) => h('li', { class: 'copy-row', 'data-choose-agent': a.id },
              h('strong', null, a.display_name || a.name),
              a.id ? idBadge(a.id, { what: 'Agent ID' }) : null,
              h('button', {
                type: 'button',
                class: 'primary',
                onclick: (e) => {
                  if (ctx && typeof ctx.go === 'function') ctx.go(`/setup?agent=${encodeURIComponent(a.id)}`);
                  else reopenSetup(ctx, a.id, e.currentTarget);
                },
              }, `Set up ${a.display_name || a.name}`)))),
            h('div', { class: 'copy-row' }, h('a', { class: 'btn', href: ctx.href('/agents') }, 'Back to Agents')))));
    }
    return h('div', { class: 'stack' },
      pageHead({ title: 'Set up an agent', lede: 'Create an agent on Agents first, then set it up.' }),
      h('div', { class: 'panel' },
        empty('No agent selected', 'Go to Agents to add an agent and start the step-by-step setup wizard.'),
        h('div', { class: 'panel-body' }, h('a', { class: 'btn primary', href: ctx.href('/agents') }, 'Go to Agents'))));
  }
  const certificate = await agentCertificate(ctx);
  if (!owner.isCurrent()) return h('div', { class: 'stack' });
  // The dialog itself resumes the stored screen for this agent (kittrial-5bb.348).
  setupDialog(ctx, { agent }, { secret: null, certificate });
  return h('div', { class: 'stack', 'data-view': 'agent-setup-wizard' },
    pageHead({ title: `Set up ${agent.display_name || agent.name}`, lede: 'Step-by-step agent setup wizard.' }),
    h('div', { class: 'panel' },
      h('div', { class: 'panel-body' },
        h('p', { class: 'small' }, 'The step-by-step setup wizard is open for ', h('strong', null, agent.display_name || agent.name), '.',
          agent.id ? [' ', idBadge(agent.id, { what: 'Agent ID' })] : null),
        h('div', { class: 'copy-row' },
          h('button', { type: 'button', class: 'primary', onclick: (e) => reopenSetup(ctx, agent.id, e.currentTarget) }, 'Reopen setup wizard'),
          h('a', { class: 'btn', href: ctx.href('/agents') }, 'Back to Agents')))));
}
