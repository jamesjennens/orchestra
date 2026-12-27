import { h, time, confirmDialog, secretDialog, toast, shortSha, copyButton } from '../dom.js';
import { pageHead, setPageKey, reviewChip, statusChip, priority, empty, field, setFieldError, formValues, act, errorState, describe, actorWords, isAccountId, ownerStepAsks, isDescriptive, idBadge, matchesEntityFilter, extractAgentIds } from '../ui.js';
import { queuePanel, detailPanel, proposeForm, myStrip } from './proposals.js';
import { proposeSection } from './proposals.js';
export { proposeSection } from './proposals.js';
import { setupHint } from './setup.js';
import { mergeSlotPanel } from './merge_slot.js';
import { guidancePanel } from './guidance.js';
import { coordinationPanel } from './coordination.js';
import { delegationsPanel } from './delegations.js';
import { expiryLine, extensionButton } from '../credentialLifetime.js';
import { historyPanel } from '../agentHistory.js';
import { switchesPanel } from './switches.js';
import { invitePanel } from './invites.js';
import { coveragePanel } from './trace.js';
import { waitTimesPanel } from './waiting.js';

const PAGE = 10;
export const canWrite = (p) => ['owner', 'coordinator', 'contributor', 'superuser'].includes(p.role);
export const isOwner = (p) => ['owner', 'superuser'].includes(p.role);
// Who decides on a contribution: an owner, or a coordinator (kittrial-5bb.209). Not who administers the project.
export const canApprove = (p) => ['owner', 'coordinator', 'superuser'].includes(p.role);
// Why a grant on record has no effect now, as the server says it (`coordinator.no_effect_because`).
export const NO_EFFECT = {
  'agent-disabled': ' — the agent is disabled',
  'account-disabled': ' — its account is disabled',
  'account-role': ' — its account is no longer a coordinator or owner here',
  'issuer-role': ' — the person who gave it is no longer an owner here',
};
// The release grant is narrower (kittrial-5bb.378): only an owner's account carries it.
export const RELEASE_NO_EFFECT = {
  'agent-disabled': ' — the agent is disabled',
  'account-disabled': ' — its account is disabled',
  'account-role': ' — its account is no longer an owner here',
  'issuer-role': ' — the person who gave it is no longer an owner here',
};
// kittrial-5bb.581: the way to the invite panel, in the page head of the overview and of People, for a person who may
// invite to this project (its owner, or a superuser) while it is not archived. The server still decides.
export function inviteAction(ctx, project) {
  const superuser = Boolean(ctx.me && ctx.me.superuser);
  if (!project || project.archived || !(isOwner(project) || superuser)) return null;
  return h('a', { class: 'btn', href: ctx.href(`/p/${project.id}/people?invite=1`), 'data-action': 'invite' }, 'Invite someone or add an agent');
}

// The page head's actions, or null when there is none (pageHead draws no empty actions box).
function headActions(...actions) {
  const shown = actions.filter(Boolean);
  return shown.length ? shown : null;
}

export const ROLE_NAMES = [['viewer', 'Viewer'], ['contributor', 'Contributor'], ['coordinator', 'Coordinator'], ['owner', 'Owner']];

async function load(ctx, pid) {
  const project = await ctx.api.project(pid);
  return project;
}

// A Tasks row waits on the reader when the server's next step is theirs (kittrial-5bb.525 c r2): the
// same rule as My work's (ui.js waitsOnReader and ownerStepAsks), with the approver check for this one
// project. An owner step counts only when it asks someone to act; one that only says what the row is
// (an epic, a record, a decision, a blocked or non-claimable row) waits on no one.
// A 'coordinator' step is the reader's only for an unassigned task under assigned claiming, where an
// owner or coordinator assigns; a held integration is released on the coordination host, never here.
export function waitsOnYou(ctx, project, t) {
  const who = t.next_action && t.next_action.who;
  if (!who || t.status === 'closed') return false;
  // an epic, a decision, a gate, a job, an event, a merge slot: never the reader's step (r3, FIXA)
  if (isDescriptive(t)) return false;
  if (who === 'coordinator') return t.review_state !== 'held' && !t.assignee && canApprove(project);
  if (who === 'owner' && !ownerStepAsks(t)) return false;
  if (who === 'owner') return canApprove(project);
  if (who === 'assignee') return Boolean(ctx.me) && t.assignee === ctx.me.id;
  return false;
}

// Who acts next on a row, from its next step and the reader: one answer for the row's bar, its
// hidden "Waits on you:" and the name in the Who acts next cell, so the three cannot disagree.
// - "You" when the step is the reader's;
// - the assignee's name for the assignee's step; "Anyone" for a claim;
// - "An owner or coordinator" for an owner step that asks someone to act, and for assigning work
//   under assigned claiming; "A coordinator, on the coordination host" for a held integration;
// - "An operator" for a row that needs operator attention;
// - "No one" for an owner step that only says what the row is (an epic, a record, a decision, a
//   blocked or non-claimable row): its own words follow, and nobody is waited on.
export function whoActsNext(ctx, project, t) {
  const step = t.next_action;
  const mine = waitsOnYou(ctx, project, t);
  let name;
  if (isDescriptive(t)) name = 'No one';       // whatever its next step says (r3, FIXA)
  else if (!step) name = null;
  else if (mine) name = 'You';
  else if (step.who === 'assignee') name = t.assignee_name || t.assignee || 'The assignee';
  else if (step.who === 'anyone') name = 'Anyone';
  else if (step.who === 'coordinator') name = t.review_state === 'held' ? 'A coordinator, on the coordination host' : 'An owner or coordinator';
  else if (ownerStepAsks(t)) name = 'An owner or coordinator';
  else if (t.review_state === 'error') name = 'An operator';
  else name = 'No one';
  return { mine, name, text: step ? step.text : null };
}

// What the Tasks key counts, in the words of the filter it was read with.
// "items", not "tasks": the server's total counts requirement records too, which this list hides
// by default (kittrial-5bb.525 r2; a server total of tasks alone is a follow-up).
function tasksKeyLabel(state, n) {
  const item = n === 1 ? 'item' : 'items';   // "1 open item", "2 open items" (r3)
  if (state.q || state.review) return 'matching ' + item;
  return state.status === 'active' ? 'open ' + item : state.status === 'closed' ? 'closed ' + item : item + ' in all';
}

export function crumbs(ctx, project, extra) {
  return [{ label: 'Projects', href: ctx.href('/projects') }, { label: project.name, href: extra ? ctx.href('/p/' + project.id) : null }].concat(extra ? [{ label: extra }] : []);
}

function archivedBanner(project) {
  return project.archived ? h('div', { class: 'banner' }, 'This project is archived. Its records are kept and readable; new work cannot be added.') : null;
}

// A record this server will not serve (project.usable === false): its task pages answer
// 409, so no page offers them. Only reading, removing access and archiving are left.
export function unusableBanner(project) {
  return project.usable === false ? h('div', { class: 'banner crit', role: 'alert' }, project.unusable_reason || 'This project cannot be used on this server.',
    ' Nothing that grants access is accepted on it; removing a member, revoking a credential and archiving still work.') : null;
}

// -- the lanes board on its own page (kittrial-5bb.416, slice 3 of
// docs/design/WEB_UX_REVIEW.md section 5; kittrial-5bb.263, docs/LANE_BOARD_DESIGN.md section 4).
// ONE read answers the board: the canonical `work lanes` read, through
// GET /v1/projects/<pid>/lanes. No age and no flag is computed here -- not the state age,
// not the last-write age, not waiting_too_long/expect_by_passed/your_move_idle -- because
// a second implementation of either on this side is exactly what the design forbids. The
// threshold below is an argument of THIS page: it travels with every read, and it is not a
// setting the page could inherit.
export const LANES_PAGE = 10;
export const LANES_DEFAULT_IDLE_MINUTES = 15;
export const LANES_IDLE_MINUTES_MIN = 1;
export const LANES_IDLE_MINUTES_MAX = 10080;
// The rule in force for this viewer, from the server's own answer (kittrial-5bb.405): the scope and
// why, never a sentence the page decided for itself. An unknown basis is stated as the scope alone.
function scopeSentence(data) {
  if (data.scope === 'own') {
    return 'You see your own lanes; installation operators, project owners and coordinators, and agents with a coordinator grant see every lane.';
  }
  if (data.scope === 'all') {
    if (data.scope_basis === 'operator') return 'You see every lane: you are an installation operator.';
    if (data.scope_basis === 'project-role') {
      if (data.scope_role !== 'coordinator' && data.scope_role !== 'owner') return 'You see every lane.';
      return 'You see every lane: your role in this project is ' + data.scope_role + '.';
    }
    if (data.scope_basis === 'superuser') return 'You see every lane: you are a superuser, who may coordinate every project.';
    if (data.scope_basis === 'coordinator-grant') return 'You see every lane: this agent holds a coordinator grant in this project.';
    return 'You see every lane.';
  }
  return 'Scope: ' + String(data.scope) + '.';
}

const LANE_FLAGS = [
  ['waiting_too_long', 'Waiting too long'],
  ['expect_by_passed', 'Expect-by passed'],
  ['your_move_idle', "Holder's move idle"],
  ['holder_retired', 'Holder retired'],
  ['agent_not_awake', 'Agent not awake'],
];

// Lane nudge slice 3 (kittrial-5bb.513; docs/design/LANE_NUDGE_DESIGN.md sec. 1.4, 5, 6):
// closed message and reason lists (nudges.py:21-23), server-computed can_nudge, and
// per-row carrier_seen from the carrier registry.
export const NUDGE_MESSAGES = [
  ['resume', 'Resume (wake and run work --mine)'],
  ['restart', 'Restart (start a fresh turn and run work --mine)'],
];
export const NUDGE_REASONS = [
  ['stalled-at-prompt', 'Stalled at prompt'],
  ['api-error', 'API error'],
  ['lost-wake', 'Lost wake'],
  ['no-answer', 'No answer'],
  ['other', 'Other'],
];
export const NUDGE_NOTE_MAX = 200;
export const NUDGE_WAIT_STATES = ['waiting-on-coordinator', 'waiting-on-review', 'waiting-on-user', 'waiting-on-own-job'];
export const NO_CARRIER_SENTENCE = 'No supervisor is running for this lane\u2019s owner, so a nudge cannot be delivered.';

const NUDGE_DETAIL_WORDS = {
  'not-at-prompt': 'not at prompt',
  'no-session': 'no session',
  'start-failed': 'start failed',
  'no-carrier': 'no carrier seen',
  'unclaimed': 'unclaimed',
  'unanswered': 'unanswered',
  'requester-lost-authority': 'requester lost authority',
};

// The server computes can_nudge on GET /v1/projects/<pid>/lanes from the same live
// CAP_COORDINATE check that POST /v1/projects/<pid>/nudges enforces; never guessed here.
export function canNudge(data) {
  return Boolean(data && data.can_nudge === true);
}

// Whether a carrier for this lane's account sent a heartbeat within the freshness window.
export function hasCarrier(lane) {
  return Boolean(lane && lane.carrier_seen === true);
}

// kittrial-5bb.588: "waiting on own job: <job>, since <t>, expected by <t>". The job and the fact are the
// worker's untrusted text: clipped to their limits and control/direction characters written as escapes here
// too, and only ever placed as text nodes (h() sets text, never markup).
const UNSAFE_CHARS = /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]/g;
function safeText(value, limit) {
  return String(value == null ? '' : value).slice(0, limit)
    .replace(UNSAFE_CHARS, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0'));
}
export function ownJobParts(entry, fmt) {
  const expected = entry.expect_by_effective || entry.expect_by;
  return ['waiting on own job: ', safeText(entry.job, 120),
    entry.state_since ? [', since ', fmt(entry.state_since)] : null,
    expected ? [', expected by ', fmt(expected)] : null];
}
export function ownJobLabelText(entry) {
  return ownJobParts(entry, String).flat(Infinity).filter((part) => part !== null).join('');
}
function ownJobLabel(entry) {
  return ownJobParts(entry, time);
}

// kittrial-5bb.588: what the worker saw locally, in its own words. Never a state: it moves no flag.
export function localFactText(fact) {
  if (!fact || typeof fact !== 'object') return null;
  return `Observed locally: ${safeText(fact.what, 160)} (${safeText(fact.kind, 24)}) at ${safeText(fact.at, 40)}`;
}
function localFactLine(fact) {
  const text = localFactText(fact);
  return text ? h('div', { class: 'small muted', 'data-local-fact': 'true' }, text) : null;
}

// The lane's own declared wait on a lanes row, matching nudges.declared_wait (nudges.py:101-118):
// only a declared waiting-on-* state counts (never an inferred/guessed wait or working).
export function declaredWait(lane) {
  const found = ((lane && lane.held) || []).filter((entry) =>
    entry && entry.declared === true && NUDGE_WAIT_STATES.includes(entry.state)
    // kittrial-5bb.588: an own-job wait stops counting once its (effective) expect_by passed, as nudges.counts_as_wait.
    && !(entry.state === 'waiting-on-own-job' && (entry.flags || []).includes('expect_by_passed')));
  if (!found.length) return null;
  found.sort((a, b) => {
    const sa = String(a.state_since || ''), sb = String(b.state_since || '');
    if (sa !== sb) return sa < sb ? -1 : 1;
    const ta = String(a.task || ''), tb = String(b.task || '');
    return ta < tb ? -1 : ta > tb ? 1 : 0;
  });
  const entry = found[0];
  return {
    task: String(entry.task || '').slice(0, 120),
    state: entry.state,
    waiting_on: entry.waiting_on ? String(entry.waiting_on).slice(0, 40) : null,
    waiting_on_name: entry.waiting_on_name || null,
    since: typeof entry.state_since === 'string' ? entry.state_since : null,
  };
}

function nudgeOutcomeNodes(nudge) {
  const detail = nudge.outcome_detail ? (NUDGE_DETAIL_WORDS[nudge.outcome_detail] || nudge.outcome_detail) : null;
  const stamp = nudge.outcome_at ? [' ', time(nudge.outcome_at)] : null;
  if (nudge.state === 'not-deliverable') {
    return ['not deliverable (', detail || 'no carrier seen', ')', stamp];
  }
  if (nudge.state === 'delivered' || nudge.state === 'restarted' || nudge.state === 'coalesced') {
    return [nudge.state, stamp];
  }
  if (nudge.state === 'failed' || nudge.state === 'expired' || nudge.state === 'cancelled') {
    return [nudge.state, detail ? `: ${detail}` : null, stamp];
  }
  return [nudge.state || 'pending', detail ? ` (${detail})` : null, stamp];
}

export function nudgeLine(lane) {
  const nudge = lane && lane.nudge;
  if (!nudge || typeof nudge !== 'object') return null;
  return h('div', { class: 'small muted', 'data-nudge': 'true', 'data-nudge-state': nudge.state || '' },
    'Nudged ', nudge.requested_at ? [time(nudge.requested_at), ' '] : null,
    'by ', nudge.requested_by_display || 'a coordinator',
    ' (', nudge.message || 'resume', '): ',
    nudgeOutcomeNodes(nudge));
}

// The server's ages are whole seconds; said as a rough span, never re-derived from a clock.
export function ageText(seconds) {
  if (seconds === null || seconds === undefined) return 'unknown';
  if (seconds < 60) return 'under a minute';
  if (seconds < 3600) return Math.floor(seconds / 60) + ' min';
  if (seconds < 86400) return Math.floor(seconds / 3600) + ' h';
  const days = Math.floor(seconds / 86400);
  return days + (days === 1 ? ' day' : ' days');
}

export function lanesPanel(ctx, project) {
  const panel = h('section', { class: 'panel', 'data-panel': 'lanes', 'aria-label': 'Lanes' });
  const state = { idle_minutes: LANES_DEFAULT_IDLE_MINUTES, cursor: null, stack: [] };
  const minutes = h('input', { type: 'number', id: 'lanes-idle-minutes', min: LANES_IDLE_MINUTES_MIN,
    max: LANES_IDLE_MINUTES_MAX, value: String(LANES_DEFAULT_IDLE_MINUTES),
    'aria-label': 'Idle minutes (1 to 10080)' });
  const message = h('span', { class: 'small muted', role: 'status' });
  // The threshold is the page's argument: changing it reads the board again from its first
  // page, because a cursor belongs to the query (limit and threshold) that minted it.
  function readAgain(value) {
    const chosen = Number(value);
    if (!Number.isInteger(chosen) || chosen < LANES_IDLE_MINUTES_MIN || chosen > LANES_IDLE_MINUTES_MAX) {
      message.textContent = `Idle minutes must be a whole number from ${LANES_IDLE_MINUTES_MIN} to ${LANES_IDLE_MINUTES_MAX}.`;
      return;
    }
    message.textContent = '';
    state.idle_minutes = chosen; state.cursor = null; state.stack = [];
    draw();
  }
  const apply = h('button', { type: 'button', onclick: () => readAgain(minutes.value) }, 'Read again');
  const head = () => h('div', { class: 'panel-head' },
    h('h2', { class: 'small', id: 'lanes-heading' }, 'Lanes'),
    h('span', { class: 'small muted hide-narrow' }, 'Who holds what, who is free, how long each has been that way, and the three flags: all of it from one board read on the server.'));
  // The threshold lives folded (mock-up lanes.html:77 'How late is late'): the page's
  // argument, never a setting. The input keeps its id; the fold keeps the hint text.
  const threshold = () => h('details', { class: 'fold' },
    h('summary', null, 'How late is late ', h('span', { class: 'fold-hint' }, `idle threshold: ${state.idle_minutes} minutes`)),
    h('div', { class: 'fold-body' },
      h('label', { class: 'small', for: 'lanes-idle-minutes' }, 'Idle minutes (1 to 10080)'),
      h('div', { class: 'toolbar' }, minutes, apply, message),
      h('p', { class: 'small muted' }, 'A lane is late when its expect-by has passed, when it has waited longer than this, or when it is the holder\u2019s own move and nothing was written for this long.')));

  // A lane row's wait in plain words (kittrial-5bb.416 r3): Who holds it, what the
  // state means, who is waited on and when, in local time. None of it is coined
  // here: the state words come from the one UI map below, the times from time(),
  // the names from the server's display_name/waiting_on_name, the flags from the read.
  const LANE_STATE_WORDS = {
    'working': 'Working',
    'waiting-on-coordinator': 'Waiting for the coordinator',
    'waiting-on-review': 'Waiting for a review',
    'waiting-on-user': 'Waiting for you: an answer',
    'waiting-on-own-job': 'Waiting on its own job',
    'idle': 'Free',
    'needs-investigation': 'Needs investigation',
  };
  function laneStateWords(entry) {
    return LANE_STATE_WORDS[entry.state] || entry.state || 'Not declared';
  }
  function laneWaitingWords(entry) {
    // The waited-on side in words: the viewer reads as `you`, a role reads as the
    // role, an actor reads as the server's waiting_on_name; unknown reads as '—'.
    if (!entry.waiting_on) return null;
    if (entry.waiting_on === 'you') return 'you';
    if (entry.waiting_on_name && entry.waiting_on_name !== entry.waiting_on) {
      return isAccountId(entry.waiting_on) ? entry.waiting_on_name : `${entry.waiting_on_name} (${entry.waiting_on})`;
    }
    return entry.waiting_on_name || (isAccountId(entry.waiting_on) ? 'someone' : entry.waiting_on);
  }

  function taskLine(entry) {
    // One HELD task row: the wait's own sentence in words, per the mock-up columns
    // (docs/design/web-ux/lanes.html: Who / Holds / Waiting for / Last wrote).
    // Lane rows carry next (the shared move sentence), flags from the read, and any
    // expect_by; review/work slugs stay in the title for the title attribute only.
    const flags = LANE_FLAGS.filter(([key]) => (entry.flags || []).includes(key));
    const review = `Review ${entry.review_state || 'none'}, move ${entry.whose_move || 'unknown'} to ${entry.next_actor || 'unknown'}`;
    const waited = laneWaitingWords(entry);
    const late = (entry.flags || []).includes('expect_by_passed') || (entry.flags || []).includes('waiting_too_long');
    const effectiveDeadline = entry.expect_by_effective || entry.expect_by;
    const recordedDeadline = entry.declared_expect_by;
    const showRecordedDeadline = recordedDeadline && (!effectiveDeadline ||
      Date.parse(recordedDeadline) !== Date.parse(effectiveDeadline));
    return h('li', { class: 'lane-task', 'data-task': entry.task, 'data-inferred': entry.inferred ? 'true' : null },
      h('a', { class: 'title', href: ctx.href(`/p/${project.id}/t/${entry.task}`), title: review }, entry.title || entry.task),
      h('div', { class: 'sub mono' }, entry.task),
      // The wait itself: plain state words, who is waited on (by name), the shared
      // move sentence, the expect-by in local time, and the server's ages as spans.
      // Waiting for / Late (kittrial-5bb.416 r3): the mock-up's Late chip plus the
      // plain sentence it explains (expect-by in local time, how long waited).
      entry.state === 'waiting-on-own-job'
        // kittrial-5bb.588: the coordinator-facing label; the job text is the worker's, set as text only.
        ? h('div', { class: 'small', 'data-own-job': 'true' }, ownJobLabel(entry))
        : null,
      entry.state === 'waiting-on-own-job' ? null : h('div', { class: 'small' }, laneStateWords(entry),
        waited ? [' · waiting for ', h('span', { class: 'who-acts' }, waited)] : null,
        entry.next ? [' — ', entry.next] : null),
      localFactLine(entry.local_fact),
      h('div', { class: 'small muted' },
        'In that state ', ageText(entry.state_age_seconds),
        showRecordedDeadline
          ? [' · ', h('span', {}, 'recorded deadline ', time(recordedDeadline)),
            late || !effectiveDeadline ? null : [' · ', h('span', {}, 'effective deadline ', time(effectiveDeadline))]]
          : effectiveDeadline ? [' · expected ', time(effectiveDeadline)] : null,
        // The holder's own wake time (kittrial-5bb.509): the SERVER says whether it has
        // come due (not_before_due); this page never reads a clock of its own.
        entry.not_before ? (entry.not_before_due
          ? [' · ', h('span', { class: 'chip warn', 'data-flag': 'timer' }, 'Overdue')]
          : [' · due ', time(entry.not_before)]) : null,
        entry.state_since ? [' · since ', time(entry.state_since)] : null),
      // A late wait says so in words: the Late chip plus the plain sentence it
      // explains (mock-up lanes.html:60 'Late / expected today 20:00, 2 hours ago').
      late ? h('div', { class: 'small' }, h('span', { class: 'chip warn', 'data-flag': 'late' }, 'Late'), ' ',
        showRecordedDeadline ? 'effective deadline ' : 'expected ',
        effectiveDeadline ? time(effectiveDeadline)
          : h('span', { class: 'muted' }, showRecordedDeadline ? 'unavailable' : 'no date was given'),
        entry.state_age_seconds != null ? [', waited ', ageText(entry.state_age_seconds)] : null) : null,
      // A row the read could not declare is GUESSED from the checkpoint text, and says so.
      entry.inferred ? h('div', { class: 'small', 'data-inferred': 'true' },
        h('span', { class: 'chip plain', title: 'The state is guessed from the checkpoint text, not declared by a lane-state record' }, 'Guessed')) : null,
      flags.length ? h('div', { class: 'small' }, flags.map(([key, label]) =>
        h('span', { class: 'chip warn', 'data-flag': key }, label))) : null);
  }

  function nudgeControls(lane, data) {
    if (!hasCarrier(lane)) {
      return h('div', { class: 'small muted', 'data-no-carrier': 'true' }, NO_CARRIER_SENTENCE);
    }
    if (!canNudge(data)) return null;
    const target = lane.actor || lane.lane;
    const formHost = h('div', { 'data-nudge-host': target });
    const openBtn = h('button', {
      type: 'button',
      'data-nudge-button': target,
      onclick: () => {
        if (formHost.childElementCount) {
          formHost.replaceChildren();
          return;
        }
        let wait = declaredWait(lane);
        let conflictText = null;
        const messageSel = h('select', { 'data-nudge-message': target, 'aria-label': 'Nudge message' },
          NUDGE_MESSAGES.map(([value, label]) => h('option', { value }, label)));
        const reasonSel = h('select', { 'data-nudge-reason': target, 'aria-label': 'Nudge reason' },
          NUDGE_REASONS.map(([value, label]) => h('option', { value }, label)));
        const noteInput = h('input', {
          type: 'text',
          'data-nudge-note': target,
          maxlength: String(NUDGE_NOTE_MAX),
          placeholder: 'For the audit log only — not sent to the lane',
          'aria-label': 'Audit note (optional, at most 200 characters, not sent to the lane)',
        });
        const ackBox = h('input', { type: 'checkbox', 'data-nudge-ack-wait': target });
        const waitHost = h('div');
        const status = h('span', { class: 'small muted', role: 'status', 'data-nudge-status': target });
        function renderWait() {
          if (!wait && !conflictText) {
            waitHost.replaceChildren();
            return;
          }
          const sentence = conflictText
            ? [conflictText]
            : ['This lane says it is waiting on ', wait.waiting_on_name || wait.waiting_on || wait.state,
               wait.since ? [' since ', time(wait.since)] : null, '. Nudge it anyway?'];
          waitHost.replaceChildren(
            h('div', { class: 'small', 'data-nudge-wait-warning': 'true' }, ...sentence),
            h('label', { class: 'check small' }, ackBox, 'I have read what this lane says it is waiting on; nudge it anyway'));
        }
        renderWait();
        async function sendNudge() {
          const msg = messageSel.value;
          const rsn = reasonSel.value;
          if (!NUDGE_MESSAGES.some(([k]) => k === msg) || !NUDGE_REASONS.some(([k]) => k === rsn)) {
            status.textContent = 'Choose a message and a reason from the list.';
            return;
          }
          const rawNote = noteInput.value || '';
          if (rawNote.length > NUDGE_NOTE_MAX || /[\x00-\x1f\x7f]/.test(rawNote)) {
            status.textContent = `Audit note must be at most ${NUDGE_NOTE_MAX} characters with no control character.`;
            return;
          }
          if ((wait || conflictText) && !ackBox.checked) {
            status.textContent = 'Confirm that you have read what this lane says it is waiting on before sending.';
            return;
          }
          status.textContent = '';
          const body = { lane: target, message: msg, reason: rsn };
          const trimmed = rawNote.trim();
          if (trimmed) body.note = trimmed;
          if (wait || conflictText) body.acknowledge_declared_wait = true;
          try {
            await ctx.api.nudgeLane(project.id, body);
            await draw();
          } catch (error) {
            if (error && error.status === 409 && !conflictText) {
              conflictText = error.message || 'This lane declared a wait. Confirm before nudging it.';
              renderWait();
              status.textContent = conflictText;
              return;
            }
            status.textContent = (error && error.message) || 'Nudge request failed.';
          }
        }
        const sendBtn = h('button', { type: 'button', 'data-nudge-submit': target, onclick: sendNudge }, 'Send nudge');
        const cancelBtn = h('button', { type: 'button', 'data-nudge-cancel': target, onclick: () => formHost.replaceChildren() }, 'Cancel');
        formHost.replaceChildren(
          h('div', { class: 'stack small', 'data-nudge-form': target },
            waitHost,
            h('label', { class: 'small' }, 'Message ', messageSel),
            h('label', { class: 'small' }, 'Reason ', reasonSel),
            h('label', { class: 'small' }, 'For the audit log only — not sent to the lane ', noteInput),
            h('div', { class: 'toolbar' }, sendBtn, cancelBtn, status)));
      },
    }, 'Nudge');
    return h('div', { class: 'small', 'data-nudge-actions': target }, openBtn, formHost);
  }

  function laneBlock(ctx, project, lane, data) {
    const held = lane.held || [];
    const raised = LANE_FLAGS.filter(([key]) => lane[key]);
    const laneCopyBtn = isAccountId(lane.lane) ? null : copyButton('Copy', lane.lane, { ariaLabel: 'Copy Agent ID ' + lane.lane, what: 'Agent ID' });
    if (laneCopyBtn) laneCopyBtn.setAttribute('data-copy-id', lane.lane);
    return h('div', { class: 'lane', 'data-lane': lane.lane, 'data-actor': lane.actor,
      'data-inferred': lane.inferred ? 'true' : null },
      h('div', { class: 'event-head' },
        // Display only (kittrial-5bb.416): the server's display_name text, never decided here.
        // Account ids (usr_...) stay hidden as text (kittrial-5bb.504); non-account lanes show id + Copy button (kittrial-5bb.583).
        h('strong', { title: isAccountId(lane.lane) ? lane.lane : null }, lane.display_name || (isAccountId(lane.lane) ? 'Someone' : lane.lane)), ' ',
        isAccountId(lane.lane) ? null : h('span', { class: 'id-chip', 'data-id-chip': lane.lane },
          isAccountId(lane.lane) ? null : h('span', { class: 'mono small muted' }, lane.lane),
          laneCopyBtn),
        ' ',
        lane.idle ? h('span', { class: 'chip', 'data-idle': 'true', title: 'This lane holds nothing' }, 'Free')
          : h('span', { class: 'chip plain' }, held.length === 1 ? '1 task held' : held.length + ' tasks held'),
        lane.inferred ? h('span', { class: 'chip plain', 'data-inferred': 'true', title: 'Guessed, not declared' }, 'Guessed') : null,
        h('span', { class: 'small muted' }, ' last write ', ageText(lane.last_write_age_seconds))),
      // Raised flags, each naming the tasks the read put under it (`flag_tasks`).
      raised.length ? h('div', { class: 'small' }, raised.map(([key, label]) => h('span', { class: 'chip warn', 'data-flag': key },
        label, (lane.flag_tasks && lane.flag_tasks[key] ? ': ' + lane.flag_tasks[key].join(', ') : '')))) : null,
      // A lane-raised fault (kittrial-5bb.398): the server's escaped, clipped text, shown until a coordinator clears it.
      lane.needs_investigation ? h('div', { class: 'small', 'data-fault': 'true' },
        h('span', { class: 'chip warn' }, 'Needs investigation'), ' ',
        h('span', null, lane.needs_investigation.reason),
        h('span', { class: 'muted' }, ' · raised ', ageText(lane.needs_investigation.age_seconds), ' ago on ',
          h('span', { class: 'mono' }, lane.needs_investigation.task),
          lane.needs_investigation.about_task ? [' about ', h('span', { class: 'mono' }, lane.needs_investigation.about_task)] : null),
        (lane.needs_investigation.earlier || []).map((older) => h('div', { class: 'muted', 'data-fault-earlier': 'true' },
          'Earlier open: ', older.reason)),
        lane.needs_investigation.earlier_omitted > 0 ? h('div', { class: 'muted', 'data-fault-omitted': 'true' },
          '+', lane.needs_investigation.earlier_omitted, ' more earlier open not shown') : null) : null,
      held.length ? h('ul', { class: 'lane-tasks' }, held.map((entry) => taskLine(entry))) : null,
      // A free lane says WHAT it holds (nothing) and WHEN it last wrote, in local
      // time: the mock-up's empty line (lanes.html:74 'Free: portal-agent ...').
      lane.idle ? h('p', { class: 'small muted' }, 'Holds nothing; free to take work. Last wrote ', lane.last_write ? time(lane.last_write) : h('span', { class: 'muted' }, 'never'), ' (', ageText(lane.last_write_age_seconds), ' ago).') : null,
      nudgeLine(lane),
      nudgeControls(lane, data));
  }

  function pager(data) {
    const shown = (data.items || []).length;
    return h('div', { class: 'pager' },
      h('span', { class: 'num' }, data.total ? `${shown} of ${data.total} lane${data.total === 1 ? '' : 's'} on this page` : ''),
      h('div', { class: 'actions' },
        h('button', { type: 'button', disabled: !state.stack.length, onclick: () => { state.cursor = state.stack.pop() || null; draw(); } }, 'Previous'),
        h('button', { type: 'button', disabled: !data.next_cursor, onclick: () => { state.stack.push(state.cursor); state.cursor = data.next_cursor; draw(); } }, 'Next')));
  }

  async function draw() {
    panel.setAttribute('aria-busy', 'true');
    let data;
    try {
      data = await ctx.api.lanes(project.id, { idle_minutes: state.idle_minutes, limit: LANES_PAGE, cursor: state.cursor });
    } catch (error) {
      // A refused read says why and offers to read again, as the neighbouring panels do.
      // A server older than this route answers 404/501: the panel then simply is not there.
      if ([404, 501].includes(error.status)) { panel.replaceChildren(); return; }
      panel.replaceChildren(head(), threshold(), errorState(error, draw));
      return;
    } finally { panel.removeAttribute('aria-busy'); }
    const lanes = data.items || [];
    const counts = data.flags || {};
    const listHost = h('div', { class: 'stack', 'data-lanes-list': 'true' });
    const renderLanes = () => {
      const shown = lanes.filter((lane) => matchesEntityFilter(state.q, {
        names: [lane.display_name],
        ids: [lane.lane, lane.actor],
      }));
      listHost.replaceChildren(...(shown.length ? shown.map((lane) => laneBlock(ctx, project, lane, data))
        : [empty(lanes.length ? 'No matching lanes' : 'No lanes to show',
          lanes.length ? 'No lane on this page matches that filter.' : 'No session holds work in this project right now.')]));
    };
    const filterInput = lanes.length ? h('input', {
      type: 'search',
      value: state.q || '',
      placeholder: 'Filter lanes by name or ID',
      'aria-label': 'Filter lanes',
      'data-filter': 'lanes',
    }) : null;
    if (filterInput) filterInput.addEventListener('input', () => { state.q = filterInput.value; renderLanes(); });
    renderLanes();
    panel.replaceChildren(head(), threshold(),
      filterInput ? h('div', { class: 'filters' }, filterInput) : null,
      h('p', { class: 'small muted', role: 'note' },
        'Reading with ', String(data.idle_minutes), ' idle minutes: ',
        LANE_FLAGS.map(([key, label]) => `${counts[key] || 0} ${label.toLowerCase()}`).join(' · '),
        '. ', scopeSentence(data)),
      listHost,
      pager(data));
  }
  draw();
  return panel;
}

export async function lanesPage(ctx, { pid }) {
  // The lanes board on its own page (kittrial-5bb.416 slice 3). The project menu
  // links here; the board is the same lanesPanel the overview used to embed, now
  // with a crumb, a heading and the board. The server's own read (not the
  // transport's answer) scopes the board; session actors of the project
  // that the name registry cannot name read as anonymized, never as another person.
  const project = await load(ctx, pid);
  if (project.usable === false) {
    return h('div', { class: 'stack' },
      pageHead({ crumbs: crumbs(ctx, project, 'Lanes'), title: 'Lanes' }),
      archivedBanner(project),
      unusableBanner(project));
  }
  return h('div', { class: 'stack' },
    pageHead({ crumbs: crumbs(ctx, project, 'Lanes'), title: 'Lanes',
      lede: 'Who holds what, what each lane waits on, and what is late.' }),
    archivedBanner(project),
    unusableBanner(project),
    lanesPanel(ctx, project));
}

// -- agent scores on their own page (kittrial-5bb.650.4 Slice 2). ONE read answers the three tables
// (per lane, per (lane, model), per model): GET /v1/projects/<pid>/scores. No number is computed
// here, the same rule as the lanes board: an unassessed contribution reads as unassessed, never
// as a held claim, and the time window is this page's argument, travelling with every read.
export const SCORE_WINDOWS = [['7', '7d'], ['30', '30d'], ['90', '90d'], ['all', 'all']];
export const SCORE_DEFAULT_DAYS = '30';
export const SCORE_PAGE = 100;

// One column: [key, short label]. Keys resolve through scoreCellValue against one server row.
export const SCORE_COLUMNS = [
  ['tasks_delivered', 'Delivered'], ['tasks_approved', 'Approved'], ['mean_rounds', 'Rounds avg'],
  ['first_round_approval_rate', 'First-round ok'], ['blocking_received', 'Blocking recv.'], ['note_received', 'Notes recv.'],
  ['blocking_raised', 'Blocking raised'], ['reviews_completed', 'Reviews'],
  ['honest_rate', 'Honest rate'], ['unassessed_count', 'Unassessed'],
  ['median_reply', 'Median reply'], ['own_move_stalls_total', 'Own-move stalls'], ['waiting_on_others_overdue', 'Overdue waits'],
];

export function scoreCellValue(row, key) {
  const rounds = (row && row.rounds) || {};
  const builder = (row && row.builder_findings) || {};
  const reviewer = (row && row.reviewer_findings) || {};
  const honest = (row && row.honest_totals) || {};
  const turnaround = (row && row.turnaround) || {};
  const stalls = (row && row.stalls) || {};
  switch (key) {
    case 'tasks_delivered': return rounds.tasks_delivered;
    case 'tasks_approved': return rounds.tasks_approved;
    case 'mean_rounds': return rounds.mean_rounds;
    case 'first_round_approval_rate': return rounds.first_round_approval_rate;
    case 'blocking_received': return builder.blocking_received;
    case 'note_received': return builder.note_received;
    case 'blocking_raised': return reviewer.blocking_raised;
    case 'reviews_completed': return reviewer.reviews_completed;
    case 'honest_rate': return honest.honest_rate;
    case 'unassessed_count': return honest.unassessed_count;
    // The lane's own reply time: verdict to next round where it has samples, else delivery to verdict.
    case 'median_reply': {
      const v = turnaround.verdict_to_next_round || {};
      const d = turnaround.delivery_to_verdict || {};
      if (v.count > 0 && v.median_seconds != null) return v.median_seconds;
      return (d.count > 0 && d.median_seconds != null) ? d.median_seconds : null;
    }
    case 'own_move_stalls_total': return stalls.own_move_stalls_total;
    case 'waiting_on_others_overdue': return stalls.waiting_on_others_overdue;
    case 'actor_count': return row.actor_count;
    case 'harness': return row.harness;
    case 'first_seen': return row.model_first_seen_date || null;
    default: return null;
  }
}

export function scoreCellText(key, value) {
  if (value === null || value === undefined) return '—';
  switch (key) {
    case 'honest_rate':
    case 'first_round_approval_rate': return (Math.round(value * 1000) / 10) + '%';
    case 'median_reply': return ageText(value);
    case 'harness': return String(value);
    default: return String(value);
  }
}

// The scope sentence in the lanes board's words, for scores: what this reader may see, and why.
export function scoresScopeSentence(data) {
  if (data.scope === 'own') {
    return 'You see your own lanes; installation operators, project owners and coordinators, and agents with a coordinator grant see every lane.';
  }
  if (data.scope_basis === 'operator') return 'You see every lane: you are an installation operator.';
  if (data.scope_basis === 'project-role') {
    if (data.scope_role && data.scope_role !== 'coordinator' && data.scope_role !== 'owner') return 'You see every lane.';
    return 'You see every lane: your role in this project is ' + String(data.scope_role || '') + '.';
  }
  if (data.scope_basis === 'superuser') return 'You see every lane: you are a superuser, who may coordinate every project.';
  if (data.scope_basis === 'coordinator-grant') return 'You see every lane: this agent holds a coordinator grant in this project.';
  return 'You see every lane.';
}

export function scoresPanel(ctx, project) {
  const pid = project.id;
  const panel = h('section', { class: 'panel', 'data-panel': 'scores', 'aria-label': 'Scores' });
  const state = { days: SCORE_DEFAULT_DAYS, q: '' };
  // Each read is numbered; only the newest one's answer is shown (a window changed mid-read).
  let reads = 0;
  let latest = null;
  const head = () => h('div', { class: 'panel-head' },
    h('h2', { class: 'small', id: 'scores-heading' }, 'Scores'),
    h('span', { class: 'small muted hide-narrow' }, 'What each lane and each model delivered, how many rounds it took, what reviewers found, whether the claims held, how fast each replied and where each stalled: all from one read on the server.'));
  // The window is redrawn with the tables after every read, so the pressed state comes from `state`.
  const windowSeg = () => h('div', { class: 'seg', role: 'group', 'aria-label': 'Time window' },
    SCORE_WINDOWS.map(([value, label]) => h('button', { type: 'button', 'data-window': value,
      'aria-pressed': String(value === state.days), onclick: () => {
        if (state.days === value) return;
        state.days = value;
        draw();
      } }, label)));
  const filterInput = h('input', { type: 'search', placeholder: 'Filter by lane or model', 'aria-label': 'Filter scores', 'data-filter': 'scores' });
  filterInput.addEventListener('input', () => { state.q = filterInput.value; if (latest) render(latest); });
  const firstCell = (kind, row) => {
    if (kind === 'lane') {
      return [h('div', { class: 'title' }, row.actor), h('div', { class: 'sub' }, 'lane')];
    }
    if (kind === 'pair') {
      return [h('div', { class: 'title' }, row.model), h('div', { class: 'sub' }, 'lane ' + row.actor)];
    }
    return [h('div', { class: 'title' }, row.model), h('div', { class: 'sub' }, row.actor_count + (row.actor_count === 1 ? ' lane' : ' lanes'))];
  };
  const table = (name, title, lede, rows, kind) => {
    const header = h('thead', null, h('tr', null, h('th', { scope: 'col' }, kind === 'lane' ? 'Lane' : 'Model'),
      SCORE_COLUMNS.map(([key, label]) => h('th', { scope: 'col', class: 'num' }, label))));
    const body = h('tbody', null, rows.map((row) => h('tr', { 'data-score-row': kind === 'pair' ? row.actor + '::' + row.model : (row.actor || row.model) },
      h('td', null, firstCell(kind, row)),
      SCORE_COLUMNS.map(([key]) => h('td', { class: 'num', 'data-col': key }, scoreCellText(key, scoreCellValue(row, key)))))));
    const content = rows.length
      ? h('div', { class: 'table-wrap' }, h('table', null, header, body))
      : empty(kind === 'lane' ? 'No scored lanes yet' : 'No scored models yet',
        'A lane appears here once it delivers, reviews, answers or declares a wait in this window.');
    return h('section', { class: 'stack', 'data-scores-table': name, 'aria-label': title },
      h('h3', null, title), lede ? h('p', { class: 'small muted' }, lede) : null, content);
  };
  function render(data) {
    const cov = data.coverage || {};
    // The filter is a lane's actor (whole or id prefix) or a model name (part of it), on the rows shown.
    const matches = (row) => !state.q.trim()
      || matchesEntityFilter(state.q, { names: [row.model], ids: [row.actor, row.model] });
    const lanes = (data.by_lane || []).filter(matches);
    const pairs = (data.by_lane_model || []).filter(matches);
    const models = (data.by_model || []).filter(matches);
    const windowWords = data.window_days == null ? 'all time' : String(data.window_days) + ' days';
    const banner = h('div', { class: 'banner info', role: 'note', 'data-scores-scope': data.scope },
      scoresScopeSentence(data), ' Window: ', windowWords, '. ',
      'Coverage: ', String(cov.tasks == null ? 0 : cov.tasks), ' tasks, ', String(cov.comments == null ? 0 : cov.comments), ' comments',
      cov.malformed_records ? ', ' + cov.malformed_records + ' skipped as malformed' : '',
      cov.unreadable_count ? ', ' + cov.unreadable_count + ' unreadable' : '', '.');
    panel.replaceChildren(head(), windowSeg(),
      h('div', { class: 'filters' }, filterInput),
      banner,
      table('lanes', 'By lane', 'One row per lane (actor).', lanes, 'lane'),
      table('lane_models', 'By lane and model', 'One row per (lane, model): a lane that switched models is measured under both.', pairs, 'pair'),
      table('models', 'By model', 'One row per model across the lanes that used it.', models, 'model'));
  }
  async function draw() {
    const asked = ++reads;
    panel.setAttribute('aria-busy', 'true');
    let data;
    try {
      data = await ctx.api.scores(pid, { days: state.days, limit: SCORE_PAGE });
    } catch (error) {
      if (asked !== reads) return;
      panel.removeAttribute('aria-busy');
      // A server older than this route answers 404/501: the page then says so and offers nothing else.
      if ([404, 501].includes(error.status)) { panel.replaceChildren(head(), empty('Scores are not served here', 'This service has no scores read for this project.')); return; }
      panel.replaceChildren(head(), windowSeg(), errorState(error, draw));
      return;
    }
    if (asked !== reads) return;
    panel.removeAttribute('aria-busy');
    latest = data;
    render(data);
  }
  draw();
  return panel;
}

export async function scoresPage(ctx, { pid }) {
  const project = await load(ctx, pid);
  if (project.usable === false) {
    return h('div', { class: 'stack' },
      pageHead({ crumbs: crumbs(ctx, project, 'Scores'), title: 'Scores' }),
      archivedBanner(project),
      unusableBanner(project));
  }
  return h('div', { class: 'stack' },
    pageHead({ crumbs: crumbs(ctx, project, 'Scores'), title: 'Scores',
      lede: 'How each lane and each model delivers, reviews, answers and stalls.' }),
    archivedBanner(project),
    unusableBanner(project),
    scoresPanel(ctx, project));
}

// The Tasks page's review-state filter, and the status filter's URL words (kittrial-5bb.522 slice 1).
export const TASK_REVIEW_FILTERS = [['', 'Any review state'], ['awaiting-review', 'Awaiting review'], ['changes-requested', 'Changes requested'], ['approved', 'Approved · not integrated'], ['withdrawn', 'Withdrawn'], ['superseded', 'Superseded'], ['none', 'No contribution']];
// A Map, not an object: `?status=constructor` is no status word (an object would answer with its inherited member).
const TASK_STATUS_OF = new Map([['active', 'active'], ['closed', 'closed'], ['all', '']]);

export async function overview(ctx, { pid }) {
  // The render that asks for URL writes (ctx.currentView), taken before anything is awaited: see ctx.setQuery.
  const view = ctx.currentView ? ctx.currentView() : undefined;
  const project = await load(ctx, pid);
  if (project.usable === false) {
    return h('div', { class: 'stack' },
      pageHead({ crumbs: crumbs(ctx, project), title: project.name }),
      archivedBanner(project),
      unusableBanner(project),
      // kittrial-5bb.522 slice 2 r2 (Should 1): members are on People since the split; credentials and
      // archiving stay on Settings.
      h('p', null, h('a', { href: ctx.href(`/p/${pid}/people`), 'data-link': 'unusable-members' }, 'Members'),
        ' · ', h('a', { href: ctx.href(`/p/${pid}/settings`), 'data-link': 'unusable-settings' }, 'Credentials and archive')));
  }
  // kittrial-5bb.522 slice 1 (.502 §1.9): the filters are the URL's query, read here and written back on each
  // change, so a filtered list is shareable, reload-safe and survives a project switch.
  const query = ctx.query && typeof ctx.query.get === 'function' ? ctx.query : new URLSearchParams('');
  const askedReview = query.get('review') || '';
  const state = { status: TASK_STATUS_OF.has(query.get('status')) ? TASK_STATUS_OF.get(query.get('status')) : 'active', q: (query.get('q') || '').trim(),
    review: TASK_REVIEW_FILTERS.some(([v]) => v === askedReview) ? askedReview : '', cursor: null, stack: [],
    requirements: query.get('requirements') === '1' };
  const writeQuery = () => {
    if (!ctx.setQuery) return;
    const params = {};
    if (state.status !== 'active') params.status = state.status || 'all';
    if (state.q) params.q = state.q;
    if (state.review) params.review = state.review;
    if (state.requirements) params.requirements = '1';
    ctx.setQuery(params, view);
  };
  const tableHost = h('div', { class: 'panel' });
  // The page is the project's Tasks list: the h1 says so, the crumb names the project.
  const head = pageHead({ crumbs: crumbs(ctx, project, 'Tasks'), title: 'Tasks', tabTitle: 'Tasks · ' + project.name, lede: project.description || null, key: 'pending',
    actions: headActions(canWrite(project) && !project.archived ? h('a', { class: 'btn primary', href: ctx.href(`/p/${pid}/new`) }, 'New task') : null,
      inviteAction(ctx, project)) });

  const search = h('input', { type: 'search', id: 'task-search', placeholder: 'Search title, description or ID', 'aria-label': 'Search tasks', value: state.q });
  // A requirement record or BRD section is a visible row the server never calls claimable
  // work (kittrial-5bb.277): it is left out of the default task view, and this filter shows
  // it again marked as a requirement. Off by default, so the Tasks page reads as tasks.
  const requirementFilter = h('input', { type: 'checkbox', id: 'show-requirements', checked: state.requirements });
  const requirementToggle = h('label', { class: 'check', for: 'show-requirements' }, requirementFilter, 'Show requirements');
  requirementFilter.addEventListener('change', () => {
    state.requirements = requirementFilter.checked; state.cursor = null; state.stack = []; writeQuery(); draw();
  });
  const statusSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Status' },
    [['active', 'Active'], ['closed', 'Closed'], ['', 'All']].map(([value, label]) => h('button', { type: 'button', 'aria-pressed': String(state.status === value), onclick: (e) => {
      state.status = value; state.cursor = null; state.stack = [];
      statusSeg.querySelectorAll('button').forEach((b) => b.setAttribute('aria-pressed', String(b === e.currentTarget)));
      writeQuery();
      draw();
    } }, label)));
  const reviewSel = h('select', { id: 'review-filter', 'aria-label': 'Review state', onchange: (e) => { state.review = e.target.value; state.cursor = null; state.stack = []; writeQuery(); draw(); } },
    TASK_REVIEW_FILTERS.map(([v, l]) => h('option', { value: v, selected: v === state.review }, l)));
  let debounce;
  search.addEventListener('input', () => { clearTimeout(debounce); debounce = setTimeout(() => { state.q = search.value.trim(); state.cursor = null; state.stack = []; writeQuery(); draw(); }, 250); });

  // Each read is numbered; only the newest one's answer is shown (kittrial-5bb.525 r2). An older answer
  // that lands last would otherwise put one filter's rows and count under another filter's words.
  let reads = 0;
  async function draw() {
    const asked = ++reads;
    tableHost.setAttribute('aria-busy', 'true');
    let page;
    try {
      page = await ctx.api.tasks(pid, { limit: PAGE, cursor: state.cursor, status: state.status, q: state.q, review_state: state.review });
    } catch (error) {
      if (asked !== reads) return;
      tableHost.removeAttribute('aria-busy');
      // A failed read has no count: the previous filter's number must not stay over the error.
      setPageKey(head, null);
      tableHost.replaceChildren(errorState(error, draw));
      return;
    }
    if (asked !== reads) return;
    tableHost.removeAttribute('aria-busy');
    const allRows = page.items;
    // The header's key (kittrial-5bb.525 slice b): the server's total for the list as filtered
    // (page.total), never the rows on this page. No total, no number.
    setPageKey(head, typeof page.total === 'number' ? { num: page.total, label: tasksKeyLabel(state, page.total), source: 'page.total' } : null);
    // Requirement records are marked by the server and, unless the filter asks for them,
    // left out of the task view (kittrial-5bb.277). The count is kept so the page can say
    // that rows were left out instead of reading as if the tracker held no work at all.
    const hiddenRequirements = allRows.filter((t) => t.requirement_record).length;
    const rows = state.requirements ? allRows : allRows.filter((t) => !t.requirement_record);
    const start = state.stack.length * PAGE;
    // The server says when some rows' review state is unknown (closed tasks with a
    // finished review, or rows past its bounded read); those show their status only.
    const partial = page.review_states_complete === false
      ? h('p', { class: 'small muted', role: 'note' }, 'Review state is not known for some tasks shown here (closed tasks, or more tasks than one read covers); they show their status only.')
      : null;
    const unread = (page.unreadable || []).length;
    const unreadable = unread
      ? h('p', { class: 'small', role: 'note' }, unread === 1 ? 'One task on the server cannot be read' : unread + ' tasks on the server cannot be read',
          ' (' + (page.unreadable || []).join(', ') + ')',
          '. Everything else is shown. Ask an operator of the server to repair ', unread === 1 ? 'it.' : 'them.',
          page.review_states_unavailable ? ' Until then review states are not shown here.' : '')
      : null;
    // Rows left out of the default view (kittrial-5bb.277): say how many and how to see
    // them, so an empty list is never mistaken for a project with no work. Said only for
    // the unfiltered view: a person who filtered for a state asked for that answer. The
    // count covers the rows the current page fetched, not the whole project.
    const leftOut = !state.requirements && hiddenRequirements && !state.q && !state.review
      ? h('p', { class: 'small muted', role: 'note' }, hiddenRequirements === 1
        ? '1 requirement record is not shown here. Turn on “Show requirements” to see it. The count covers the rows on this page.'
        : hiddenRequirements + ' requirement records are not shown here. Turn on “Show requirements” to see them. The count covers the rows on this page.')
      : null;
    tableHost.replaceChildren(
      ...(unreadable ? [unreadable] : []),
      ...(leftOut ? [leftOut] : []),
      rows.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'stack-narrow task-list-project' },
        h('caption', { class: 'visually-hidden' }, 'Tasks in ' + project.name),
        // Slice 3 (kittrial-5bb.416): the task list leads with STATE and WHO ACTS NEXT,
        // the assignee display name plus the next_action text, both straight server text.
        h('thead', null, h('tr', null, h('th', { scope: 'col', class: 'task-title-column' }, 'Task'),
          h('th', { scope: 'col', class: 'task-state-column' }, 'State'),
          h('th', { scope: 'col', class: 'task-next-column' }, 'Who acts next'),
          h('th', { scope: 'col', class: 'hide-narrow num task-updated-column' }, 'Updated'))),
        h('tbody', null, rows.map((t) => { const acts = whoActsNext(ctx, project, t); return h('tr', { class: 'row-link task-row' + (acts.mine ? ' mine' : ''), 'data-waits-on-you': acts.mine ? 'true' : null, 'data-requirement': t.requirement_record ? 'true' : null, onclick: (e) => { if (e.target.tagName !== 'A') ctx.go(`/p/${pid}/t/${t.id}`); } },
          h('td', { class: 'task-title-cell' },
            // The bar on a row that waits on the reader is visual; a screen reader hears it here.
            acts.mine ? h('span', { class: 'visually-hidden' }, 'Waits on you: ') : null,
            // A requirement record is marked plainly and points at the Requirements page,
            // never offered as ordinary work (kittrial-5bb.277).
            t.requirement_record ? h('span', { class: 'chip', title: 'A requirement record, not claimable work' }, 'Requirement') : null,
            h('a', { class: 'title task-list-title', href: ctx.href(`/p/${pid}/t/${t.id}`), title: t.title || t.id }, t.title || t.id),
            h('div', { class: 'sub' }, t.priority != null ? [priority(t.priority), ' · '] : null, h('span', { class: 'mono' }, t.id),
              t.requirement_record ? [' · ', h('a', { href: ctx.href(`/p/${pid}/requirements`) }, 'Edit on Requirements')] : null)),
          // A row the server could not read is listed, and says so (kittrial-5bb.169).
          // WHO ACTS NEXT (kittrial-5bb.416): the server's assignee display name plus
          // its next_action text; an unnamed holder reads as the id-free word the
          // mock-up uses, never a bare id and never a null. A task id is a tracker
          // id, not an actor id: assignee_name already resolved it (or left it
          // absent), so the fallback here is the server id only when a stale row
          // carries an assignee with no name yet, and otherwise 'anyone'.
          // Stays textContent: untrusted text stays text.
          h('td', { class: 'task-state-column' }, t.unreadable ? h('span', { class: 'chip crit' }, 'Cannot be read') : t.review_state && t.review_state !== 'none' ? reviewChip(t.review_state) : statusChip(t.status)),
          // Who acts next: the name from whoActsNext (the same answer as the bar), then the step's own words.
          h('td', { class: 'who-acts-cell task-next-column', 'data-who-acts': acts.name || 'unknown' },
            h('span', { class: 'who-acts' + (acts.mine ? ' you' : '') + (acts.name === 'No one' ? ' none' : '') },
              acts.mine ? h('b', null, acts.name) : (acts.name || '—'),
              ' · ',
              (acts.text || '—'))),
          h('td', { class: 'hide-narrow muted num task-updated-column' }, t.updated_at ? time(t.updated_at) : '')); })))) :
        empty(state.q || state.review ? 'No matching tasks' : 'No tasks yet', state.q || state.review ? 'Try a different search or filter.' : canWrite(project) && !project.archived ? 'Define the first task for this project.' : null),
      ...(partial ? [partial] : []),
      h('div', { class: 'pager' },
        h('span', { class: 'num' }, page.total ? `${start + 1}–${start + rows.length} of ${page.total}` : ''),
        h('div', { class: 'actions' },
          h('button', { type: 'button', disabled: !state.stack.length, onclick: () => { state.cursor = state.stack.pop() || null; draw(); } }, 'Previous'),
          h('button', { type: 'button', disabled: !page.next_cursor, onclick: () => { state.stack.push(state.cursor); state.cursor = page.next_cursor; draw(); } }, 'Next'))));
  }
  draw();

  // "My contributions" strip: filled after the page is shown, so the task list never
  // waits for it; it stays empty on a server without the proposal routes.
  const strip = h('div');
  myStrip(ctx, pid).then((node) => { if (node) strip.replaceChildren(node); }).catch(() => {});
  // For owners, while setup steps are left: one line linking to them. Filled after the
  // page is shown, and silent when the server has no setup route.
  const setupLine = h('div');
  setupHint(ctx, project).then((node) => { if (node) setupLine.replaceChildren(node); }).catch(() => {});

  const toolbar = h('div', { class: 'toolbar' }, search, statusSeg, reviewSel, requirementToggle);
  // Summary strip FIRST, then the Tasks panel with the toolbar in its head, then
  // the Coordinator tools fold (mock-up project.html:44-89; r3 review item b2).
  const summary = h('section', { class: 'summary', 'aria-label': 'This project now' },
    h('div', { class: 'chips' },
      h('span', { class: 'chip', 'data-summary': 'open' }, 'Tasks'),
      h('span', { class: 'chip plain', 'data-summary': 'review' }, 'Review states vary by row')),
    h('div', { class: 'meta' }, 'Who acts next is named on each row.'));
  const tasksPanel = (host) => h('section', { class: 'panel', 'aria-labelledby': 'tasks-heading' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small', id: 'tasks-heading' }, 'Tasks'), toolbar),
    host);

  const oe = project.overdue_escalations;
  let overdueBanner = null;
  if (oe && oe.unavailable) {
    overdueBanner = h('div', { class: 'banner warn', 'data-banner': 'overdue-escalations', 'data-unavailable': 'true' },
      'Waiting status unavailable (some wait data could not be read)',
      ' · ',
      h('a', { href: ctx.href(`/p/${pid}/waiting`) }, 'Open Waiting'));
  } else if (oe && (oe.overdue_count || oe.silent_count || oe.project_visible_count || oe.unreadable_count || oe.partial
      || oe.snooze_journal_incomplete || oe.snooze_journal_damaged_count
      || (Array.isArray(oe.snooze_journal_warnings) && oe.snooze_journal_warnings.length))) {
    const unreadableCount = Number(oe.unreadable_count || 0);
    const hasJournalIssue = Boolean(
      oe.snooze_journal_incomplete || oe.snooze_journal_damaged_count
      || (Array.isArray(oe.snooze_journal_warnings) && oe.snooze_journal_warnings.length)
    );
    const unreadableNote = unreadableCount ? `${unreadableCount} unreadable task(s) (counts partial)` : null;
    const journalNote = hasJournalIssue ? 'Snooze history incomplete or damaged (counts may be partial)' : null;
    const otherPartialNote = (oe.partial && !unreadableCount && !hasJournalIssue)
      ? 'Waiting counts may be partial'
      : null;
    const isPartial = Boolean(oe.partial || unreadableCount || hasJournalIssue);
    overdueBanner = h('div', {
      class: 'banner warn',
      'data-banner': 'overdue-escalations',
      'data-partial': isPartial ? 'true' : null,
    },
      [
        oe.overdue_count ? `${oe.overdue_count} overdue wait(s)` : null,
        oe.unreached_count ? `${oe.unreached_count} owner NOT reached` : null,
        oe.silent_count ? `${oe.silent_count} silent lane(s)` : null,
        oe.project_visible_count ? `${oe.project_visible_count} project-wide (+24h)` : null,
        unreadableNote,
        journalNote,
        otherPartialNote,
      ].filter(Boolean).join(' · '),
      ' · ',
      h('a', { href: ctx.href(`/p/${pid}/waiting`) }, 'Open Waiting'));
  }

  return h('div', { class: 'stack' },
    head,
    archivedBanner(project),
    unusableBanner(project),
    overdueBanner,
    setupLine,
    // Slice 3 (kittrial-5bb.416): the task list first; the merge slot, guidance and
    // onboarding fold into one closed Coordinator tools details; the lanes board
    // moved to its own Lanes page (lanesPage + the menu link) with a link left here.
    // r3: the summary strip leads, the toolbar heads the Tasks panel (mock-up
    // project.html:44-80), then the fold (project.html:82-89); the overview text is
    // the summary, the strip link, the panel, the fold.
    summary,
    // kittrial-5bb.425 part 2: one line per trace view with its counts; each opens its view.
    coveragePanel(ctx, pid),
    tasksPanel(tableHost),
    h('p', { class: 'small muted' }, 'The Lanes board has its own page (',
      h('a', { href: ctx.href(`/p/${pid}/lanes`) }, 'Lanes'), '), where a coordinator reads it.'),
    h('details', { class: 'fold' },
      h('summary', null, 'Coordinator tools ',
        h('span', { class: 'fold-hint' }, 'merge slot · guidance · onboarding')),
      h('div', { class: 'fold-body tools' }, mergeSlotPanel(ctx, project), guidancePanel(ctx, project))),
    waitTimesPanel(ctx, pid),
    strip);
}

export async function reviews(ctx, { pid }) {
  const view = ctx.currentView ? ctx.currentView() : undefined;
  const project = await load(ctx, pid);
  // One proposal, or the propose form, replaces the lists on the same page
  // (/p/{pid}/reviews?proposal=<key> and ?propose=1): no separate route.
  const key = ctx.query.get('proposal');
  if (key || ctx.query.get('propose')) {
    const reviewsCrumb = [{ label: 'Projects', href: ctx.href('/projects') }, { label: project.name, href: ctx.href('/p/' + project.id) },
      { label: 'Reviews', href: ctx.href(`/p/${pid}/reviews`) }, { label: key ? 'Proposal' : 'Propose a requirement' }];
    return h('div', { class: 'stack' },
      pageHead({ crumbs: reviewsCrumb, title: key ? 'Requirement proposal' : 'Propose a requirement' }),
      archivedBanner(project),
      key ? await detailPanel(ctx, pid, key) : proposeForm(ctx, pid));
  }
  const [data, proposals] = await Promise.all([ctx.api.queue(pid), queuePanel(ctx, pid)]);
  // The disposable server calls an approved contribution "approved"; the canonical
  // review projection calls it "awaiting-integration". Both land in one group.
  const groups = [
    [['awaiting-review', 'legacy-review-ready'], 'Awaiting review', 'An owner needs to approve or request changes. These stay listed until someone acts, however old.'],
    [['changes-requested'], 'Changes requested', 'Waiting on the contributor to deliver a revision.'],
    [['approved', 'awaiting-integration'], 'Approved · not yet integrated', 'Accepted work that still needs integrating. Holds and dependencies are shown on each task.'],
    [['error'], 'Needs operator attention', 'The review record could not be read cleanly; an operator has to repair it.'],
  ];
  const openRequests = (t) => (t.open_requests ?? (t.requests || []).filter((r) => r.status === 'open').length);
  // kittrial-5bb.522 slice 1 (.502 §1.9): one group or all, from the URL's `review` and written back to it, so
  // the filter is shareable, reload-safe and survives a project switch. Any state of a group selects it.
  const asked = (ctx.query && typeof ctx.query.get === 'function' && ctx.query.get('review')) || '';
  const groupOf = (state) => (groups.find(([keys]) => keys.includes(state)) || [[]])[0][0] || '';
  let shown = groupOf(asked);
  const groupsHost = h('div', { class: 'stack', 'data-review-groups': '' });
  const filterSel = h('select', { id: 'reviews-filter', 'aria-label': 'Show', onchange: (e) => {
    shown = e.target.value;
    if (ctx.setQuery) ctx.setQuery(shown ? { review: shown } : {}, view);
    drawGroups();
  } }, [['', 'All groups']].concat(groups.map(([keys, title]) => [keys[0], title]))
    .map(([v, l]) => h('option', { value: v, selected: v === shown }, l)));
  const filterLine = h('div', { class: 'filters', 'data-reviews-filter': '' },
    h('label', { class: 'small', for: 'reviews-filter' }, 'Show '), filterSel);
  function drawGroups() {
    groupsHost.replaceChildren(...groupNodes());
  }
  function groupNodes() {
    return groups.filter(([keys]) => !shown || keys[0] === shown).map(([keys, title, note]) => {
      const key = keys[0];
      const rows = data.items.filter((t) => keys.includes(t.review_state));
      if (key === 'error' && !rows.length && !shown) return null;   // empty: hidden unless it is the group asked for
      // Slice 5 (kittrial-5bb.427, design 2.7): groups with items first, and an
      // empty contribution group is one line, not a panel.
      const body = rows.length ? h('section', { class: 'panel', 'aria-labelledby': 'g-' + key },
        h('div', { class: 'panel-head' }, h('h2', { class: 'small', id: 'g-' + key }, title, ' ', h('span', { class: 'nav-count' }, rows.length)), h('span', { class: 'small muted hide-narrow' }, note)),
        h('div', { class: 'table-wrap' }, h('table', null,
          h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Task'), h('th', { scope: 'col' }, 'Contribution'), h('th', { scope: 'col', class: 'hide-narrow' }, 'Open requests'), h('th', { scope: 'col', class: 'hide-narrow' }, 'Waiting since'))),
          h('tbody', null, rows.map((t) => h('tr', { class: 'row-link', onclick: (e) => { if (e.target.tagName !== 'A') ctx.go(`/p/${pid}/t/${t.id}`); } },
            h('td', null, h('a', { class: 'title', href: ctx.href(`/p/${pid}/t/${t.id}`) }, t.title), h('div', { class: 'sub' }, t.assignee_name || 'Unassigned'),
              t.recommended ? h('span', { class: 'chip ok', title: 'A reviewer recommends approving this revision. An owner still decides.' }, 'Recommended') : null),
            h('td', null, t.contribution ? [t.contribution.revision ? h('span', null, 'Revision ', t.contribution.revision, ' · ') : null, h('code', null, shortSha(t.contribution.commit))] : '—'),
            h('td', { class: 'hide-narrow num' }, String(openRequests(t))),
            h('td', { class: 'hide-narrow muted' }, (t.contribution && t.contribution.at) || t.updated_at ? time((t.contribution && t.contribution.at) || t.updated_at) : ''))))))) :
        h('p', { class: 'empty-line' }, `${title}: none.`);
      // Review b1 (kittrial-5bb.427 r2): the empty 'error' group above is null,
      // so filter before sorting — sorting first reads .rows of null and the
      // Reviews page crashes in the normal case (no error-state item).
      return { key, rows: rows.length, body };
    }).filter(Boolean).sort((a, b) => b.rows - a.rows).map(({ body }) => body);
  }
  drawGroups();
  return h('div', { class: 'stack' },
    pageHead({ crumbs: crumbs(ctx, project, 'Reviews'), title: 'Reviews', lede: 'Requirement proposals and every contribution in flight, grouped by who has to act next.' }),
    proposals,
    data.complete === false ? h('div', { class: 'banner' }, 'This list is incomplete: the project has more contributions in flight than one read covers.') : null,
    filterLine,
    groupsHost,
    proposeSection(ctx, pid, { folded: true }));
}

// One sentence, said on the page and again before the form: whose feedback this is
// (kittrial-5bb.279). The project's own work goes into tasks, comments and requirements.
const FEEDBACK_LEDE = "Orchestra feedback is about Orchestra itself - the tools, the process and the coordination - not about this project's own work, which goes into tasks, comments and requirements.";

export async function feedback(ctx, { pid }) {
  const project = await load(ctx, pid);
  const list = h('div', { class: 'panel' });
  const adding = h('div');
  async function draw() {
    let data;
    try { data = await ctx.api.feedback(pid); } catch (error) {
      if (error && error.status === 501) {
        // A server that keeps no feedback answers 501 to reading and to sending it. That is
        // not a fault to try again: say that it is not there, and offer no form that can only fail.
        adding.replaceChildren();
        list.replaceChildren(h('div', { role: 'status' }, empty('Feedback is not available on this server',
          'This Orchestra server does not keep feedback yet, so none can be read or sent from this page. Until it does, write what you found on the task it concerns, or tell the people who run the project.')));
        return;
      }
      list.replaceChildren(errorState(error, draw)); return;
    }
    list.replaceChildren(data.items.length ? h('ul', { class: 'timeline panel-body', 'aria-label': 'Feedback' }, data.items.map((f) => h('li', null,
      h('span', { class: 'dot ' + (f.status === 'resolved' ? 'ok' : 'warn'), 'aria-hidden': 'true' }),
      h('div', null,
        h('div', { class: 'event-head' }, h('strong', null, f.author_name || f.actor || ''), time(f.at || f.created_at),
          f.status ? h('span', { class: 'chip ' + (f.status === 'open' ? 'warn' : 'ok') }, f.status === 'open' ? 'Open' : 'Resolved') : null),
        h('p', { class: 'event-body prose' }, f.text),
        f.triage ? h('p', { class: 'small muted' }, 'Triage: ', f.triage) : null)))) :
      empty('No feedback yet', 'Problems, ideas and friction reported by the team appear here.'));
  }
  const form = h('form', { class: 'form', novalidate: true },
    field({ id: 'fb-text', label: 'What happened, or what would help?', type: 'textarea', maxlength: 2000, hint: 'Up to 2,000 characters. Visible to project members.' }),
    h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Submit feedback')));
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const text = formValues(form)['fb-text'].trim();
    if (!text) return setFieldError(form, 'fb-text', 'Write something first.');
    setFieldError(form, 'fb-text', '');
    const saved = await act(form.querySelector('button'), () => ctx.api.addFeedback(pid, { text }), { success: 'Feedback submitted' });
    if (saved) { form.reset(); draw(); }
  });
  if (canWrite(project) && !project.archived) adding.replaceChildren(h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Add feedback')), h('div', { class: 'panel-body' }, h('p', { class: 'small muted' }, FEEDBACK_LEDE), form)));
  draw();
  return h('div', { class: 'stack' },
    pageHead({ crumbs: crumbs(ctx, project, 'Orchestra feedback'), title: 'Orchestra feedback', lede: FEEDBACK_LEDE }),
    adding,
    list);
}

// The per-project claiming setting (kittrial-5bb.352). Owners and coordinators set it;
// every member sees the value and who set it, and the page explains what each value
// means. The server reads the value fresh from the project's own file, so the answer
// here is not a cached tracker read.
export function claimingPanel(ctx, project) {
  const host = h('section', { class: 'panel', 'data-panel': 'claiming' });
  const block = project.claiming || { claiming: 'open', set_by: null, set_at: null, set_via: null };
  // The SERVER's answer, not the page's role guess (kittrial-5bb.352 review item S2):
  // GET /v1/projects/PID answers can_coordinate from the same live CAP_COORDINATE check
  // the PUT route uses, so the control appears exactly when the save would be allowed
  // (a superuser who is neither a member nor a granted agent is the case that differed).
  const canSet = canSetClaiming(project);
  function draw(value) {
    const chosen = value || block.claiming || 'open';
    const warned = block.source === 'damaged' ? block.warning : null;
    const select = h('select', { id: 'claiming-value', 'aria-label': 'How work is handed out' },
      h('option', { value: 'open', selected: chosen === 'open' }, 'Workers may claim open tasks'),
      h('option', { value: 'assigned', selected: chosen === 'assigned' }, 'Only coordinators assign work'));
    const save = h('button', { type: 'button', class: 'primary', onclick: async (e) => {
      try {
        const result = await act(e.currentTarget, () => ctx.api.setProjectClaiming(project.id, select.value),
          { success: 'Claiming setting saved' });
        if (result && result.claiming) Object.assign(block, result);
        draw(select.value);
      } catch { /* the refusal is shown beside the control */ }
    } }, 'Save');
    host.replaceChildren(
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'How work is handed out')),
      h('div', { class: 'panel-body' },
        h('p', { class: 'muted' }, chosen === 'assigned'
          ? 'Only this project’s coordinators assign work: unassigned tasks are not offered as claimable and a claim of one is refused. A task already assigned to you can still be started.'
          : 'Any member who may write tasks can claim an open, unassigned task. That is the default.'),
        canSet ? h('div', { class: 'toolbar' }, h('label', { class: 'check', for: 'claiming-value' }, 'Claiming'), select, save) : null,
        h('p', { class: 'small muted' },
          (chosen === 'assigned' ? 'Set to “only coordinators assign”' : 'Set to “workers may claim open tasks”'),
          block.set_by ? [' by ', h('span', { class: 'mono' }, block.set_by)] : null,
          block.set_at ? [' ', time(block.set_at)] : null,
          block.set_via ? [' (', block.set_via, ')'] : null,
          block.source === 'default' ? ' — the default; nobody has changed it.' : '.'),
        warned ? h('p', { class: 'small', role: 'status' }, warned) : null,
        h('p', { class: 'small muted' }, 'This setting is stored with the project and carried by its backup. An older kit that does not know it reads the project as open, so after a rollback to an older release claiming is open again until it is set here again.')));
  }
  draw();
  return host;
}

// Who may write to a task (kittrial-ebjl): one line on the Settings page, read only. The server's own warning is
// shown with it, so a project that says "held" is never shown as protected by a kit that does not check it.
export function taskWritesLine(project) {
  const block = project.task_writes;
  if (!block) return null;
  return h('p', { class: 'small muted', 'data-note': 'task-writes' }, 'Who may write to a task: ',
    block.task_writes === 'open' ? 'every member who may write tasks (open)' : 'only its holder and the coordinators (held)',
    block.set_by ? [', set by ', h('span', { class: 'mono' }, block.set_by)] : null,
    block.set_at ? [' ', time(block.set_at)] : null,
    block.set_via ? [' (', block.set_via, ')'] : null,
    block.source === 'default' ? ' — the default; nobody has changed it.' : '.',
    block.warning ? [' ', h('span', { role: 'status' }, block.warning)] : null);
}

// How a coordinator agent is judged when it approves (kittrial-5bb.438). The server says whether this
// caller may change it (can_set_agent_approval, the PUT route's own CAP_PROJECT_ADMIN check); every
// member sees the value and who set it. Text only.
export function agentApprovalPanel(ctx, project) {
  const host = h('section', { class: 'panel', 'data-panel': 'agent-approval' });
  const block = Object.assign({ mode: 'by-agent', set_by: null, set_at: null, set_by_display_name: null },
    project.agent_approval || {});
  const canSet = Boolean(project.can_set_agent_approval) && !project.archived && project.usable !== false;
  function draw() {
    const chosen = block.mode === 'by-person' ? 'by-person' : 'by-agent';
    const select = h('select', { id: 'agent-approval-value', 'aria-label': 'How a coordinator agent is judged when it approves' },
      h('option', { value: 'by-agent', selected: chosen === 'by-agent' }, 'A coordinator agent may approve another agent of the same person'),
      h('option', { value: 'by-person', selected: chosen === 'by-person' }, 'Strict: all agents of a person count as one party'));
    const save = h('button', { type: 'button', class: 'primary', onclick: async (e) => {
      try {
        const result = await act(e.currentTarget, () => ctx.api.setAgentApproval(project.id, select.value),
          { success: 'Agent approval setting saved' });
        if (result && result.mode) Object.assign(block, result, { damaged: false });
        draw();
      } catch { /* the refusal is shown beside the control */ }
    } }, 'Save');
    host.replaceChildren(
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Approvals by coordinator agents')),
      h('div', { class: 'panel-body' },
        h('p', { class: 'muted' }, chosen === 'by-person'
          ? 'Strict: an agent holding the coordinator grant never approves work by its own person or by any agent of that person.'
          : 'An agent holding the coordinator grant may approve work delivered by another agent of the same person, or under a worker credential of that person issued with a name no other account has held, or under a label below the person’s account id (account/label), which only that person’s worker credential issued without a name can write. It never approves its own work (its sub-workers included), its person’s own work under the bare account id, or work under a name another account has held. That is the default.'),
        canSet ? h('div', { class: 'toolbar' }, h('label', { class: 'check', for: 'agent-approval-value' }, 'Agent approvals'), select, save) : null,
        h('p', { class: 'small muted' },
          chosen === 'by-person' ? 'Set to strict' : 'Set to “another agent of the same person may be approved”',
          block.set_by ? [' by ', h('span', { class: 'mono' }, block.set_by_display_name || block.set_by)] : null,
          block.set_at ? [' ', time(block.set_at)] : null,
          block.set_by ? '.' : ' — the default; nobody has changed it.'),
        block.damaged ? h('p', { class: 'small', role: 'status' }, 'The stored setting could not be read, so the strict rule applies until an owner saves it again.') : null,
        h('p', { class: 'small muted' }, 'People are not affected: whether a person may approve their own agent’s work is the server’s own setting.')));
  }
  draw();
  return host;
}

// Whether the project sends an automatic resume nudge to a lane idle past twice the threshold
// (kittrial-5bb.514). Off by default; only a project owner or superuser by session may change it.
export function autoNudgePanel(ctx, project) {
  const host = h('section', { class: 'panel', 'data-panel': 'auto-nudge' });
  const block = Object.assign({ enabled: false, set_by: null, set_at: null, set_by_display_name: null },
    project.auto_nudge || {});
  const canSet = Boolean(project.can_set_auto_nudge) && !project.archived && project.usable !== false;
  function draw() {
    const enabled = block.enabled === true;
    const select = h('select', { id: 'auto-nudge-value', 'aria-label': 'Automatic lane nudges' },
      h('option', { value: 'off', selected: !enabled }, 'Off — nudges are sent only when a coordinator asks'),
      h('option', { value: 'on', selected: enabled }, 'On — nudge a lane once per idle episode after twice the threshold'));
    const save = h('button', { type: 'button', class: 'primary', onclick: async (e) => {
      try {
        const result = await act(e.currentTarget, () => ctx.api.setAutoNudge(project.id, select.value === 'on'),
          { success: 'Automatic lane nudge setting saved' });
        if (result && typeof result.enabled === 'boolean') Object.assign(block, result, { damaged: false });
        draw();
      } catch { /* the refusal is shown beside the control */ }
    } }, 'Save');
    host.replaceChildren(
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Automatic lane nudges')),
      h('div', { class: 'panel-body' },
        h('p', { class: 'muted' }, enabled
          ? 'A lane whose move is its own, with no declared wait and not retired, receives at most one automatic resume nudge per idle episode after twice the idle threshold (at least 30 minutes), at most once per 6 hours and twice per 24 hours.'
          : 'Automatic lane nudges are off. A lane is nudged only when a coordinator requests it. That is the default.'),
        canSet ? h('div', { class: 'toolbar' }, h('label', { class: 'check', for: 'auto-nudge-value' }, 'Automatic nudges'), select, save) : null,
        h('p', { class: 'small muted' },
          enabled ? 'Set to on' : 'Set to off',
          block.set_by ? [' by ', h('span', { class: 'mono' }, block.set_by_display_name || block.set_by)] : null,
          block.set_at ? [' ', time(block.set_at)] : null,
          block.set_by ? '.' : ' — the default; nobody has changed it.'),
        block.damaged ? h('p', { class: 'small', role: 'status' }, 'The stored setting could not be read, so automatic nudges stay off until an owner saves it again.') : null));
  }
  draw();
  return host;
}

// One-route rule (a) (kittrial-5bb.522 slice 4): every place that adds a person to a project or sets their
// role calls this one helper -> PUT /v1/projects/{pid}/members/{uid} (ctx.api.setMember).
export function setProjectMember(ctx, pid, uid, role) {
  return ctx.api.setMember(pid, uid, role);
}

// The members panel (moved unchanged from Members & settings to People, kittrial-5bb.522 slice 2).
// `coordination` is the Who-coordinates panel on the same page, read again after a role change.
// `head` is People's page header (kittrial-5bb.525 slice b, on .522's People page): the members read sets its
// key, the project's member count.
function membersPanel(ctx, project, coordination, head) {
  const pid = project.id;
  const owner = isOwner(project);
  // Its own selector: the role options belong to the members list, never to another
  // panel's control (the claiming setting has data-panel="claiming" instead).
  const membersHost = h('div', { class: 'panel', 'data-panel': 'members' });

  async function drawMembers() {
    let data;
    try { data = await ctx.api.members(pid); } catch (error) { setPageKey(head, null); membersHost.replaceChildren(errorState(error, drawMembers)); return; }
    const rows = data.items.slice().sort((a, b) => a.display_name.localeCompare(b.display_name));
    const members = typeof data.total === 'number' ? data.total : data.next_cursor ? null : rows.length;
    setPageKey(head, members === null ? null : { num: members, label: members === 1 ? 'member' : 'members', source: typeof data.total === 'number' ? 'members.total' : 'members.items' });
    membersHost.replaceChildren(
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Members ', h('span', { class: 'nav-count' }, rows.length)), h('span', { class: 'small muted hide-narrow' }, 'Viewers read · contributors claim and deliver · coordinators also approve · owners also manage')),
      h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Person'), h('th', { scope: 'col' }, 'Role'), owner ? h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')) : null)),
        h('tbody', null, rows.map((m) => {
          const select = h('select', { 'aria-label': 'Role for ' + m.display_name, disabled: !owner || project.archived },
            ROLE_NAMES.map(([r, label]) => h('option', { value: r, selected: r === m.role }, label)));
          select.addEventListener('change', async () => {
            try { await act(select, () => setProjectMember(ctx, pid, m.user_id, select.value), { success: `${m.display_name} is now ${select.value}` }); }
            catch { select.value = m.role; }
            drawMembers(); coordination.draw();
          });
          return h('tr', null,
            h('td', null, h('div', { class: 'title' }, m.display_name), h('div', { class: 'sub' }, m.username, m.agent_of_name ? ' · agent of ' + m.agent_of_name : '', m.disabled ? ' · account disabled' : '')),
            h('td', null, owner ? select : h('span', { class: 'role' }, m.role)),
            owner ? h('td', null, h('button', { type: 'button', class: 'danger', disabled: project.archived, onclick: async (e) => {
              const ok = await confirmDialog({ title: `Remove ${m.display_name}?`, body: 'They lose access to this project immediately, including any worker credentials they issued. Their past contributions stay in the record.', confirmLabel: 'Remove', danger: true });
              if (!ok) return;
              try { await act(e.currentTarget, () => ctx.api.removeMember(pid, m.user_id), { success: 'Removed' }); } catch { /* shown */ }
              drawMembers(); coordination.draw();
            } }, 'Remove')) : null);
        })))),
      // Not `null`: replaceChildren writes a null argument out as the word "null", which is what a member
      // who is not an owner saw under this table.
      ...(owner && !project.archived ? [addMemberForm()] : []));
  }

  function addMemberForm() {
    const form = h('form', { class: 'panel-body', novalidate: true },
      h('div', { class: 'form-row' },
        field({ id: 'm-username', label: 'Add by username', placeholder: 'e.g. lena', required: true }),
        field({ id: 'm-role', label: 'Role', type: 'select', value: 'contributor', options: ROLE_NAMES })),
      h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Add member')));
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const v = formValues(form);
      const username = v['m-username'].trim().replace(/^@/, '');
      if (!username) return setFieldError(form, 'm-username', 'Enter a username.');
      let account;
      try { account = await ctx.api.lookup(username, pid); } catch (error) {
        return setFieldError(form, 'm-username', error.status === 404 ? 'No active account has that username.' : describe(error));
      }
      setFieldError(form, 'm-username', '');
      try { await act(form.querySelector('button[type=submit]'), () => setProjectMember(ctx, pid, account.id, v['m-role']), { success: `${account.display_name} added as ${v['m-role']}` }); } catch { return; }
      drawMembers(); coordination.draw();
    });
    return form;
  }

  drawMembers();
  return membersHost;
}

// The agents that work in this project (moved unchanged to the Agents section, kittrial-5bb.522 slice 2).
function projectAgentsPanel(ctx, project, coordination) {
  const pid = project.id;
  const owner = isOwner(project);
  const agentsHost = h('div');
  let filterText = '';

  // The agents that work in this project, and which of them coordinate it (kittrial-5bb.209). An owner
  // gives and removes the grant here; the server says why when a grant cannot be given.
  async function drawAgents() {
    if (!owner) { agentsHost.replaceChildren(); return; }
    let data;
    try { data = await ctx.api.projectAgents(pid); } catch (error) { agentsHost.replaceChildren(errorState(error, drawAgents)); return; }
    const rows = (data.items || []).slice().sort((a, b) => a.name.localeCompare(b.name));
    const tbody = h('tbody');
    const rowOf = (a) => {
      const grant = a.coordinator;
      const release = a.release;
      const change = async (e, call, done) => {
        try { await act(e.currentTarget, call, { success: done }); } catch { /* the refusal is shown */ }
        drawAgents(); coordination.draw();
      };
      return h('tr', { 'data-agent': a.id, 'data-coordinator': grant ? String(grant.effective) : 'none',
        'data-release': release ? String(release.effective) : 'none' },
        h('td', null, a.name,
          a.id ? h('div', { class: 'sub' }, idBadge(a.id, { what: 'Agent ID' })) : null,
          a.enabled ? null : h('div', { class: 'sub' }, 'Disabled'),
          historyPanel(() => ctx.api.projectAgentHistory(pid, a.id))),
        h('td', { 'data-account-cell': a.owner || '' }, a.owner_display_name || a.owner,
          a.owner ? h('div', { class: 'sub' }, idBadge(a.owner, { what: 'Account ID' })) : null),
        h('td', null, !grant ? h('span', { class: 'muted' }, 'No') :
          [h('span', { class: 'chip ' + (grant.effective ? 'ok' : 'plain') }, grant.effective ? 'Coordinates' : 'Granted, no effect'),
            h('div', { class: 'sub' }, 'by ', grant.granted_by_display_name || grant.granted_by, ' ', time(grant.granted_at),
              grant.effective ? null : (NO_EFFECT[grant.no_effect_because] || NO_EFFECT['account-role']))]),
        h('td', null, !release ? h('span', { class: 'muted' }, 'No') :
          [h('span', { class: 'chip ' + (release.effective ? 'ok' : 'plain') }, release.effective ? 'May release' : 'Granted, no effect'),
            h('div', { class: 'sub' }, 'by ', release.granted_by_display_name || release.granted_by, ' ', time(release.granted_at),
              release.effective ? null : (RELEASE_NO_EFFECT[release.no_effect_because] || RELEASE_NO_EFFECT['account-role']))]),
        h('td', null, (a.credentials || []).map((c) => h('div', { class: 'stack', 'data-credential': c.id },
          h('code', { class: 'small' }, c.id), expiryLine(c),
          !project.archived && a.enabled && c.working ? extensionButton(a, c,
            () => ctx.api.extendProjectAgentCredential(pid, a.id, c.id), drawAgents) : null))),
        h('td', null, project.archived ? null : h('div', { class: 'stack' },
          grant ?
            h('button', { type: 'button', class: 'danger', 'aria-label': 'Remove the coordinator grant from ' + a.name,
              onclick: (e) => change(e, () => ctx.api.revokeCoordinator(pid, a.id), `${a.name} no longer coordinates`) }, 'Remove grant') :
            h('button', { type: 'button', 'aria-label': 'Let ' + a.name + ' coordinate this project',
              onclick: (e) => change(e, () => ctx.api.grantCoordinator(pid, a.id), `${a.name} coordinates this project`) }, 'Make coordinator'),
          release ?
            h('button', { type: 'button', class: 'danger', 'aria-label': 'Remove the release grant from ' + a.name,
              onclick: (e) => change(e, () => ctx.api.revokeRelease(pid, a.id), `${a.name} may no longer record releases`) }, 'Remove release grant') :
            h('button', { type: 'button', 'aria-label': 'Let ' + a.name + ' record releases in this project',
              onclick: (e) => change(e, () => ctx.api.grantRelease(pid, a.id), `${a.name} may record releases`) }, 'Allow releases'))));
    };
    const renderRows = () => {
      const shown = rows.filter((a) => matchesEntityFilter(filterText, {
        names: [a.name, a.owner_display_name],
        ids: [a.id, a.owner],
      }));
      tbody.replaceChildren(...(shown.length ? shown.map(rowOf) : [h('tr', null, h('td', { colspan: '6', class: 'small muted' }, 'No agents match this filter.'))]));
    };
    const filterInput = rows.length ? h('input', {
      type: 'search',
      value: filterText,
      placeholder: 'Filter by agent or account name or ID',
      'aria-label': 'Filter project agents',
      'data-filter': 'project-agents',
    }) : null;
    if (filterInput) filterInput.addEventListener('input', () => { filterText = filterInput.value; renderRows(); });
    if (rows.length) renderRows();
    agentsHost.replaceChildren(h('section', { class: 'panel', 'data-panel': 'project-agents' },
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Agents in this project ', h('span', { class: 'nav-count' }, rows.length)),
        h('span', { class: 'small muted hide-narrow' }, 'A coordinating agent may approve other accounts’ work here; never its own account’s. A release grant only lets it record release facts')),
      filterInput ? h('div', { class: 'panel-body' }, h('div', { class: 'filters' }, filterInput)) : null,
      rows.length ? h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Agent'), h('th', { scope: 'col' }, 'Account'), h('th', { scope: 'col' }, 'Coordinator'), h('th', { scope: 'col' }, 'Release'), h('th', { scope: 'col' }, 'Agent credentials'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')))),
        tbody)) : h('div', { class: 'panel-body' }, empty('No agents here yet', 'A member grants their own agent this project on the Agents page.'))));
  }

  drawAgents();
  return agentsHost;
}

// The hand-over walkthrough's link, on People and Agents as on Settings (PROJECT_CROSS_SECTION_DESIGN.md §3.6;
// kittrial-5bb.522 slice 2 r2, note 3): the walkthrough's steps are fixed on these two pages.
function handoverLink(ctx, pid) {
  return h('p', null, h('a', { href: ctx.href(`/p/${pid}/handover`), 'data-link': 'handover' }, 'Hand this project to a coordinator'));
}

export async function people(ctx, { pid }) {
  const project = await load(ctx, pid);
  const owner = isOwner(project);
  const coordination = coordinationPanel(ctx, project);
  // The header (kittrial-5bb.525 slice b): the key is the project's member count, from the members read (its
  // total, or the rows when the read says there is no further page); the next action, for an owner, takes the
  // reader to the "Add by username" form below.
  const head = pageHead({ crumbs: crumbs(ctx, project, 'People'), title: 'People', lede: owner ? 'Manage who can see and change this project.' : 'Only project owners can change membership.',
    key: 'pending', actions: headActions(owner && !project.archived ? h('button', { type: 'button', class: 'primary', 'data-next-action': 'add-member', onclick: () => {
      const input = document.getElementById('m-username');
      if (!input) return;
      input.scrollIntoView({ block: 'center' });
      input.focus({ preventScroll: true });
    } }, 'Add a member') : null, inviteAction(ctx, project)) });
  return h('div', { class: 'stack' },
    head,
    archivedBanner(project),
    unusableBanner(project),
    handoverLink(ctx, pid),
    membersPanel(ctx, project, coordination, head),
    // kittrial-5bb.578: invite links, moved with the members from Members & settings to People.
    invitePanel(ctx, project),
    coordination.node);
}

export async function projectAgents(ctx, { pid }) {
  const project = await load(ctx, pid);
  const owner = isOwner(project);
  const coordination = coordinationPanel(ctx, project);
  return h('div', { class: 'stack' },
    pageHead({ crumbs: crumbs(ctx, project, 'Agents'), title: 'Agents', lede: owner ? 'Which agents work here and which of them coordinate.' : null }),
    archivedBanner(project),
    unusableBanner(project),
    handoverLink(ctx, pid),
    owner ? projectAgentsPanel(ctx, project, coordination)
      : h('p', { 'data-note': 'agents-owner-only' }, 'Only this project’s owners see its agents here. Your own agents are under ', h('a', { href: ctx.href('/agents') }, 'Agents'), '.'),
    coordination.node);
}

// Who may save how work is claimed here (kittrial-5bb.522 slice 3, R7): the claiming panel and the Settings lede
// ask this one condition, so the lede never offers a Save the panel does not show. The server's can_coordinate
// (the live CAP_COORDINATE check), and the project is neither archived nor unusable.
export function canSetClaiming(project) {
  return Boolean(project && project.can_coordinate) && !project.archived && project.usable !== false;
}

// The Settings lede, true for each role (kittrial-5bb.522 slice 2 r2, Should 3): a coordinator who is not an
// owner can save how work is handed out (the claiming PUT needs coordinate), and nothing else on the page.
export function settingsLede(project, owner) {
  if (owner) return 'How work is claimed and approved, credentials, activity and archiving.';
  if (canSetClaiming(project)) return 'You can change how work is handed out; only project owners can change the rest.';
  return 'Only project owners can change these.';
}

export async function settings(ctx, { pid }) {
  const project = await load(ctx, pid);
  const owner = isOwner(project);
  const credsHost = h('div');
  const auditHost = h('div');
  // Delegated decision rights (kittrial-5bb.407): read by every member; recorded only by a person owner.
  const delegated = delegationsPanel(ctx, project, { owner: project.role === 'owner' });

  async function drawCreds() {
    const canCoord = canApprove(project);
    if (!owner && !canCoord) { credsHost.replaceChildren(); return; }
    const issueVerifier = h('button', { type: 'button', disabled: project.archived, onclick: async (e) => {
      const result = await act(e.currentTarget, () => ctx.api.issueCredential(pid, ['verify'], 'Verifier credential')).catch(() => null);
      if (!result) return;
      secretDialog({ title: 'Verifier credential issued', body: 'Give this to the independent CI or verifier runner that records commit and CI observations for this project. It is shown once and never again, holds only the verify scope, and cannot read tasks or approve.', secret: result.credential.secret });
      if (owner) drawCreds();
    } }, 'Issue verifier credential');
    if (!owner) {
      credsHost.replaceChildren(h('section', { class: 'panel' },
        h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Standards verifier credential'), issueVerifier),
        h('div', { class: 'panel-body' }, h('p', { class: 'small muted' }, 'Coordinators and owners can issue a dedicated verify-only credential for recording commit diffs and CI observations.'))));
      return;
    }
    let data;
    try { data = await ctx.api.credentials(pid); } catch (error) { credsHost.replaceChildren(errorState(error, drawCreds)); return; }
    const issue = h('button', { type: 'button', disabled: project.archived, onclick: async (e) => {
      const result = await act(e.currentTarget, () => ctx.api.issueCredential(pid, ['tasks', 'checkpoints', 'reviews'], 'Worker credential')).catch(() => null);
      if (!result) return;
      secretDialog({ title: 'Worker credential issued', body: 'Give this to the agent or script that will work on this project. It is shown once and never again. It can do no more than you can, and stops working if you lose access.', secret: result.credential.secret });
      drawCreds();
    } }, 'Issue credential');
    credsHost.replaceChildren(h('section', { class: 'panel' },
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Worker credentials'), h('div', { class: 'actions' }, issue, issueVerifier)),
      data.items.length ? h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Label'), h('th', { scope: 'col' }, 'Issued by'), h('th', { scope: 'col', class: 'hide-narrow' }, 'Scopes'), h('th', { scope: 'col', class: 'hide-narrow' }, 'Expires'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')))),
        h('tbody', null, data.items.map((c) => h('tr', null,
          h('td', null, c.label, c.revoked ? h('div', { class: 'sub' }, 'Revoked') : null),
          h('td', { title: c.user_id || null }, actorWords(c.user_name, c.user_id, 'someone')),
          h('td', { class: 'hide-narrow mono small' }, c.scopes.join(', ')),
          h('td', { class: 'hide-narrow muted' }, time(c.expires_at)),
          h('td', null, c.revoked ? null : h('button', { type: 'button', class: 'danger', onclick: async (e) => {
            if (!(await confirmDialog({ title: 'Revoke this credential?', body: `“${c.label}” stops working immediately, including for requests already queued.`, confirmLabel: 'Revoke', danger: true }))) return;
            try { await act(e.currentTarget, () => ctx.api.revokeCredential(pid, c.id), { success: 'Credential revoked' }); } catch { /* shown */ }
            drawCreds();
          } }, 'Revoke'))))))) :
        empty('No worker credentials', 'Agents and scripts use a credential instead of a password. Issue one per worker.')));
  }

  let auditFilter = '';
  async function drawAudit() {
    if (!owner) { auditHost.replaceChildren(); return; }
    let data;
    try { data = await ctx.api.audit(pid, { limit: 20 }); } catch (error) { auditHost.replaceChildren(errorState(error, drawAudit)); return; }
    const items = data.items || [];
    const tbody = h('tbody');
    const idsOf = (a) => {
      const fromRow = a.agent && typeof a.agent.id === 'string' && a.agent.id ? [a.agent.id] : [];
      const fromDetail = extractAgentIds(a.detail).filter((id) => !fromRow.includes(id));
      return { fromRow, fromDetail, all: [...fromRow, ...fromDetail] };
    };
    const rowOf = (a) => {
      const { fromRow, fromDetail } = idsOf(a);
      return h('tr', { 'data-audit-action': a.action || '' },
        h('td', { class: 'muted' }, time(a.time)),
        h('td', { title: a.user_id || null }, actorWords(a.user_name, a.user_id, 'someone')),
        h('td', { class: 'mono small' },
          a.action, a.outcome && a.outcome !== 'committed' ? ' · ' + a.outcome : '',
          fromRow.map((id) => h('div', { class: 'sub' }, a.agent && a.agent.name ? [a.agent.name, ' '] : null, idBadge(id, { what: 'Agent ID' }))),
          fromDetail.map((id) => h('div', { class: 'sub' }, idBadge(id, { what: 'Agent ID' })))),
        h('td', { class: 'hide-narrow' }, a.detail || ''));
    };
    const renderRows = () => {
      const shown = items.filter((a) => {
        const { all } = idsOf(a);
        return matchesEntityFilter(auditFilter, {
          names: [a.action, a.detail, a.user_name, a.agent && a.agent.name],
          ids: [...all, a.user_id],
        });
      });
      tbody.replaceChildren(...(shown.length ? shown.map(rowOf) : [h('tr', null, h('td', { colspan: '4', class: 'small muted' }, 'No audit rows match this filter.'))]));
    };
    const filterInput = items.length ? h('input', {
      type: 'search',
      value: auditFilter,
      placeholder: 'Filter audit by action, detail, or agent ID',
      'aria-label': 'Filter audit',
      'data-filter': 'audit',
    }) : null;
    if (filterInput) filterInput.addEventListener('input', () => { auditFilter = filterInput.value; renderRows(); });
    if (items.length) renderRows();
    auditHost.replaceChildren(h('section', { class: 'panel', 'data-panel': 'audit' },
      h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Recent activity (audit)')),
      filterInput ? h('div', { class: 'panel-body' }, h('div', { class: 'filters' }, filterInput)) : null,
      items.length ? h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'When'), h('th', { scope: 'col' }, 'Who'), h('th', { scope: 'col' }, 'Action'), h('th', { scope: 'col', class: 'hide-narrow' }, 'Detail'))),
        tbody)) :
        empty('No administrative activity yet', null)));
  }

  drawCreds(); drawAudit();

  const danger = owner && !project.archived ? h('section', { class: 'panel' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Archive project')),
    h('div', { class: 'panel-body' },
      h('p', { class: 'muted' }, 'Archiving stops new work and hides the project from active lists. Nothing is deleted: tasks, reviews and history stay readable to members.'),
      h('div', null, h('button', { type: 'button', class: 'danger', onclick: async (e) => {
        if (!(await confirmDialog({ title: `Archive “${project.name}”?`, body: 'Members keep read access to all records. New tasks, claims and contributions will be refused.', confirmLabel: 'Archive project', danger: true }))) return;
        try { await act(e.currentTarget, () => ctx.api.archiveProject(pid), { success: 'Project archived' }); } catch { return; }
        await ctx.refreshProjects(); ctx.render();
      } }, 'Archive project')))) : null;

  return h('div', { class: 'stack' },
    pageHead({ crumbs: crumbs(ctx, project, 'Settings'), title: 'Settings', lede: settingsLede(project, owner) }),
    archivedBanner(project),
    unusableBanner(project),
    // kittrial-5bb.442: the hand-over walkthrough, checked live (each member reads their own).
    // kittrial-5bb.447: notes between the coordinators of linked projects, in the same line (no new panel).
    h('p', null, h('a', { href: ctx.href(`/p/${pid}/handover`), 'data-link': 'handover' }, 'Hand this project to a coordinator'),
      ' · ', h('a', { href: ctx.href(`/p/${pid}/notes`), 'data-link': 'notes' }, 'Notes between coordinators')),
    claimingPanel(ctx, project), taskWritesLine(project),
    agentApprovalPanel(ctx, project), autoNudgePanel(ctx, project),
    // kittrial-5bb.434: the installation switches that refuse a web write, for a coordinator.
    switchesPanel(ctx, project),
    delegated.node, credsHost, auditHost, danger);
}
