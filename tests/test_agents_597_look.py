"""kittrial-5bb.597 slice 1, measured: the Agents page with 30 agents, as a table with a side panel.

A real headless Chromium (found as test_site_look_523 finds it: ORCHESTRA_WEB_TEST_BROWSER, else chromium/chrome on
PATH) boots the real web/js/app.js and web/css/app.css over file:// on a stub transport that answers one fixed roster:
30 invented agents of 3 invented owners in 4 invented projects, seen by a superuser who owns some of them. The page's
clock starts at one fixed moment, so every run shows the same ages and expiries. Four scenarios are measured (SCENARIOS):
the default table, a row opened by a click on one of its cells (1280 and 375 px), and a filtered list. It skips when
no browser is found.

KITTRIAL_597_SHOTS, when set to a folder, also writes a screenshot of each scenario there. tests/capture_agents_597.py
does the same without unittest; the page, the roster and the checks are all from this file.

The Python here is kept to what 3.6 has (tests/test_old_interpreter.py): no capture_output, text or fromisoformat.
"""
import html
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_site_look_523 import find_browser  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CSS = ROOT / 'web' / 'css' / 'app.css'
JS = ROOT / 'web' / 'js'
SHOTS_ENV = 'KITTRIAL_597_SHOTS'

# ---------- the roster (all names invented) ----------

NOW = datetime(2026, 11, 16, 9, 30, tzinfo=timezone.utc)
ME = 'usr_00000000000000a1'
OWNERS = {ME: 'Tamsin Quillfeather', 'usr_00000000000000b2': 'Orrin Blackthistle', 'usr_00000000000000c3': 'Vesper Marrowgate'}
OWNER_IDS = list(OWNERS)
PROJECTS = {'alpha': 'Alpha Lighthouse', 'beta': 'Beta Orchard', 'gamma': 'Gamma Foundry', 'delta': 'Delta Archive'}
OPENED = 'agt_02'
COUNT_KEYS = ('claimable', 'claimed', 'changes_requested', 'awaiting_review', 'blocked', 'in_progress',
              'awaiting_integration', 'review_errors', 'checkpoint_errors', 'read_errors', 'review_recommended',
              'to_review', 'newer_activity', 'guidance', 'comment_attention', 'review_requested', 'reassigned_away',
              'actionable', 'waiting_on_others')
#: The counts the side panel lists when they are not zero (notes/CONTRACT.md, data-claim-count).
PANEL_COUNTS = ('claimed', 'in_progress', 'blocked', 'changes_requested', 'awaiting_review', 'awaiting_integration',
                'claimable', 'comment_attention')
WARNING_DAYS, URGENT_DAYS = 7, 3

# number, name, owner (index), server state, role, projects, coordinator in, days to the newest key's expiry
AGENTS = (
    (1, 'Copper Wren', 0, 'working', 'worker', 'alpha beta', '', 24),
    (2, 'Lantern Moth', 0, 'changes-requested', 'worker', 'alpha gamma', 'alpha', 2),
    (3, 'Juniper Vole', 0, 'idle', 'worker', 'beta', '', 41),
    (4, 'Saffron Pike', 1, 'waiting-review', 'worker', 'alpha', '', 6),
    (5, 'Marble Stoat', 0, 'changes-requested', 'worker', 'alpha', '', 33),
    (6, 'Thistle Crane', 1, 'blocked', 'worker', 'gamma delta', '', 28),
    (7, 'Lantern Finch', 0, 'working', 'worker', 'alpha delta', '', 19),
    (8, 'Pewter Newt', 0, 'not-awake', 'worker', 'beta gamma', '', 52),
    (9, 'Bramble Tern', 1, 'working', 'reviewer', 'beta', '', 1),
    (10, 'Quartz Heron', 2, 'error', 'worker', 'delta', '', 37),
    (11, 'Lantern Reed', 1, 'changes-requested', 'worker', 'alpha beta', '', 30),
    (12, 'Velvet Shrew', 2, 'unknown', 'reviewer', 'gamma', '', 44),
    (13, 'Cobalt Lark', 0, 'idle', 'reviewer', 'alpha beta gamma delta', '', 5),
    (14, 'Hazel Otter', 0, 'working', 'worker', 'gamma', '', 26),
    (15, 'Ember Snipe', 1, 'waiting-integration', 'worker', 'alpha', '', 22),
    (16, 'Willow Marten', 2, 'idle', 'worker', 'beta', '', None),
    (17, 'Onyx Plover', 2, 'not-computed', 'worker', 'delta', '', 48),
    (18, 'Clover Badger', 0, 'blocked', 'worker', 'beta delta', 'beta delta', 35),
    (19, 'Lantern Dusk', 2, 'changes-requested', 'worker', 'beta', '', 17),
    (20, 'Rowan Siskin', 1, 'working', 'worker', 'gamma', 'gamma', 39),
    (21, 'Indigo Hare', 2, 'waiting-review', 'reviewer', 'alpha gamma', '', 21),
    (22, 'Flint Curlew', 2, 'not-awake', 'worker', 'delta', '', 3),
    (23, 'Sorrel Weasel', 0, 'idle', 'worker', 'alpha', '', 55),
    (24, 'Amber Dunlin', 1, 'working', 'worker', 'beta gamma', '', 14),
    (25, 'Slate Ermine', 2, 'waiting-integration', 'worker', 'gamma', '', 31),
    (26, 'Maple Godwit', 0, 'idle', 'worker', 'alpha', '', None),
    (27, 'Cinder Rook', 1, 'error', 'worker', 'alpha delta', '', 46),
    (28, 'Fennel Mole', 2, 'idle', 'reviewer', 'beta', '', 29),
    (29, 'Topaz Avocet', 0, 'working', 'worker', 'delta', 'delta', 12),
    (30, 'Birch Dormouse', 1, 'idle', 'worker', 'gamma', '', None),
)
DISABLED = ('agt_16', 'agt_26')
NEVER_SEEN = 'agt_30'
MACHINES = {1: 'desk-larch', 2: 'desk-larch', 5: 'shed-laptop', 7: 'desk-larch', 8: 'attic-mini', 13: 'shed-laptop', 14: 'attic-mini',
            4: 'loft-tower', 9: 'loft-tower', 10: 'porch-box'}
NOTES = {2: 'Wake it from the left window; it reads the hand-over first.', 5: 'Runs only while the shed is open.',
         8: 'Restart the editor when it stops answering.', 9: 'Reviews in the morning.'}
#: The counts of the opened agent (three moves of its own, one it waits for) and of the others by state.
OPENED_COUNTS = {'claimed': 4, 'in_progress': 1, 'blocked': 1, 'changes_requested': 1, 'awaiting_review': 1, 'claimable': 3}
STATE_COUNTS = {
    'working': {'claimed': 2, 'in_progress': 2, 'claimable': 4}, 'changes-requested': {'claimed': 2, 'changes_requested': 1, 'in_progress': 1},
    'blocked': {'claimed': 1, 'blocked': 1, 'claimable': 2}, 'waiting-review': {'claimed': 1, 'awaiting_review': 1},
    'waiting-integration': {'claimed': 1, 'awaiting_integration': 1}, 'error': {'read_errors': 1}, 'unknown': {'claimable': 1},
    'not-awake': {'claimed': 1, 'in_progress': 1}, 'idle': {'claimable': 5}}
SUMMARIES = {
    'working': '2 claimed task(s) in flight, 2 not delivered yet; 4 claimable.',
    'changes-requested': '1 contribution(s) have changes requested; act on them first.',
    'blocked': '1 task(s) have unresolved blockers or dependencies.',
    'waiting-review': '1 contribution(s) waiting for a human review decision.',
    'waiting-integration': '1 approved contribution(s) waiting for integration; nothing for the agent to do.',
    'error': '1 project work read(s) failed; counts are incomplete. Retry the work read.',
    'unknown': 'Incomplete work read: at least 1 claimable task(s) observed; check project work for more.',
    'not-awake': 'Not awake (window-closed).', 'not-computed': 'Not computed.',
    'idle': 'Idle: 5 claimable task(s), nothing in flight.'}


def iso(days=0.0, hours=0.0):
    """The fixed moment, moved by so much, as the service writes it."""
    return (NOW + timedelta(days=days, hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')


def key(number, letter, created, expires, used_hours=None, working=True, revoked=False):
    """One credential as an agent read carries it (http_auth.py credential_view, _credential_expiry_view)."""
    soon = working and expires <= WARNING_DAYS
    return {'id': 'cred_%02d_%s' % (number, letter), 'project': None, 'agent': 'agt_%02d' % number, 'label': 'invented key ' + letter,
            'scopes': ['read', 'tasks', 'checkpoints', 'reviews'], 'actor': 'agt_%02d' % number, 'revoked': revoked,
            'created_at': iso(-created),
            'last_used': None if used_hours is None else (NOW - timedelta(hours=used_hours)).timestamp(),   # epoch seconds
            'expires_at': iso(expires), 'working': working, 'expires_soon': soon,
            'agent_credential_warning_days': WARNING_DAYS, 'agent_credential_urgent_days': URGENT_DAYS,
            'expiry_warning': ('urgent' if expires <= URGENT_DAYS else 'warning') if soon else None}


def keys_of(number, expires):
    if number == 30:
        return []                                                                 # made, never given a key
    if expires is None:
        return [key(number, 'a', 60, 20, used_hours=400, working=False, revoked=True)]          # disabled
    keys = [key(number, 'c', 20, expires, used_hours=number)]
    if number == 2:                                    # one key that ended and one replaced: both are old keys
        keys = [key(2, 'a', 120, -30, used_hours=800, working=False), key(2, 'b', 60, 11, used_hours=130)] + keys
    elif number == 14:                                 # a replaced key that something still uses
        keys = [key(14, 'b', 50, 32, used_hours=3)] + keys
    elif number in (6, 21):                            # a key that ended
        keys = [key(number, 'a', 95, -5, used_hours=140, working=False)] + keys
    return keys


def attention_of(number, state):
    counts = {}
    if state != 'not-computed':
        counts = dict.fromkeys(COUNT_KEYS, 0)
        counts.update(OPENED_COUNTS if number == 2 else STATE_COUNTS[state])
    short = state in ('error', 'unknown')
    return {'state': state, 'summary': SUMMARIES[state], 'counts': counts, 'truncated': short, 'snapshot_truncated': short,
            'own_tasks_truncated': short, 'actions_truncated': False, 'computed_at': None if state == 'not-computed' else iso()}


def wake_of(number, state):
    """The owner's wake object (wake_status.owner_wake_view): full for a reporting editor, else unknown."""
    if state != 'not-awake':
        return {'wake_state': 'unknown', 'wake_reason': None, 'not_awake_since': None, 'last_wake_at': None,
                'bridge_version': None, 'client_kind': None}
    return {'wake_state': 'not-awake', 'wake_reason': 'window-closed', 'not_awake_since': iso(hours=-number),
            'last_wake_at': iso(hours=-number - 1), 'bridge_version': '0.0.0-example', 'client_kind': 'vscode-bridge',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 6, 'poll_seconds': 60, 'updated_at': iso(hours=-number)}


def roster():
    """The 30 agents as GET /v1/agents answers them to a superuser (http_auth.py agent_view)."""
    items = []
    for number, name, owner, state, role, projects, coordinates, expires in AGENTS:
        aid = 'agt_%02d' % number
        items.append({
            'id': aid, 'name': name, 'owner': OWNER_IDS[owner], 'owner_display_name': OWNERS[OWNER_IDS[owner]],
            'tool': ('Example Editor', 'Example Terminal', 'Example Cloud')[number % 3], 'model': None, 'model_first_seen_at': None,
            'machine': MACHINES.get(number), 'notes': NOTES.get(number), 'enabled': aid not in DISABLED, 'actor': aid,
            'projects': projects.split(), 'owner_grantable_projects': list(PROJECTS), 'created_at': iso(-150 + number),
            'last_seen_at': None if aid == NEVER_SEEN else iso(hours=-(number * number) / 20.0),
            'credentials': keys_of(number, expires), 'scopes': ['read', 'tasks', 'checkpoints', 'reviews'], 'scopes_source': 'set',
            'claim_limit': 3 if number == 2 else 1, 'scopes_differ': [], 'role': role,
            'working_directory': '/example/agents/' + name.lower().replace(' ', '-'),
            'coordinates': [{'project': pid, 'effective': True} for pid in coordinates.split()],
            'coordinate_grantable_projects': [], 'attention': attention_of(number, state), 'wake': wake_of(number, state)})
    return items


def soonest(agent):
    """The earliest expiry of a working key, or None (ISO text of one shape sorts as time)."""
    return min([c['expires_at'] for c in agent['credentials'] if c['working']] or [None])


def warning_of(agent):
    levels = [c['expiry_warning'] for c in agent['credentials'] if c['working'] and c['expires_soon']]
    return 'urgent' if 'urgent' in levels else 'warning' if levels else None


def in_default_order(items):
    """Soonest expiry first, no working key last, ties by name."""
    return sorted(items, key=lambda a: (soonest(a) is None, soonest(a) or '', a['name'].lower()))


# ---------- the scenarios ----------

FILTERS = {'project': 'alpha', 'status': 'feedback', 'q': 'lantern'}
SCENARIOS = (
    {'name': 'default', 'shot': 'agents-30-default-1280.png', 'width': 1280, 'height': 800},
    {'name': 'selected', 'shot': 'agents-30-selected-1280.png', 'width': 1280, 'height': 800, 'open': OPENED, 'cell': 'col-seen'},
    {'name': 'filtered', 'shot': 'agents-30-filtered-1280.png', 'width': 1280, 'height': 800, 'filters': FILTERS},
    # Below 640 px the Last seen column is not shown: the click is on the State cell.
    {'name': 'selected-phone', 'shot': 'agents-30-selected-375.png', 'width': 375, 'height': 812, 'open': OPENED, 'cell': 'col-state'},
)


def scenario(name):
    return [s for s in SCENARIOS if s['name'] == name][0]


def matching(items, project=None, status=None, q=None):
    """The filters of the filtered scenario, said a second time here so the page is not its own judge."""
    return [a for a in items if (project is None or project in a['projects'])
            and (status is None or a['attention']['state'] == 'changes-requested')
            and (q is None or q in a['name'].lower())]


# ---------- the page ----------

PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>k597</title>
<link rel="stylesheet" href="@@CSS@@">
<script>
// The page's clock starts at the roster's moment and runs on from there.
(() => {
  const Real = Date, started = Real.now(), fixed = @@NOW@@;
  globalThis.Date = class extends Real {
    constructor(...args) { if (args.length) super(...args); else super(fixed + (Real.now() - started)); }
    static now() { return fixed + (Real.now() - started); }
  };
})();
// Before the app starts, and without a hashchange event.
history.replaceState(null, '', '#/agents');
</script></head>
<body><script type="module">import '@@JS@@/app.js'; import '@@JS@@/views/agents.js';</script>
<div id="app"></div>
<script type="module">
const DATA = @@DATA@@;
const S = DATA.scenario;
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const all = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const one = (selector, root = document) => root.querySelector(selector);
const text = (node) => (node ? node.textContent.replace(/\s+/g, ' ').trim() : null);
const round = (n) => Math.round(n * 100) / 100;
const box = (node) => { const r = node.getBoundingClientRect(); return { left: round(r.left), top: round(r.top), width: round(r.width), height: round(r.height) }; };
const shown = (node) => node.getClientRects().length > 0 && getComputedStyle(node).display !== 'none';
const rows = () => all('.agent-table tbody tr[data-agent]');
const ids = () => rows().map((tr) => tr.getAttribute('data-agent'));
const hashQuery = () => Object.fromEntries(new URLSearchParams(location.hash.split('?')[1] || ''));
async function until(what, done) {
  for (let i = 0; i < 400; i += 1) { if (done()) return; await wait(20); }
  throw new Error('waited in vain for ' + what);
}
const out = { errors: [], requests: [], unexpected: [] };
window.addEventListener('error', (event) => out.errors.push('page error: ' + event.message));
window.addEventListener('unhandledrejection', (event) => out.errors.push('unhandled: ' + String(event.reason && event.reason.stack || event.reason).slice(0, 400)));

// The service, as far as this page asks it. Anything else is a 404 and is reported.
function transport(method, path) {
  const [route] = path.split('?');
  out.requests.push(method + ' ' + route);
  const ok = (data) => Promise.resolve({ status: 200, data: JSON.parse(JSON.stringify(data)) });
  if (method === 'GET') {
    if (route === '/v1/sessions/current') return ok({ user: DATA.me, via: 'session', csrf_token: 'stub-value' });
    if (route === '/v1/projects') return ok({ items: DATA.projects });
    if (route === '/v1/accounts') return ok({ items: DATA.accounts });
    if (route === '/v1/scores') return ok({ by_lane: [] });
    if (route === '/v1/agents') return ok({ items: DATA.agents, total: DATA.agents.length, next_cursor: null, multiple_owners: true, extend_all_expiring: true, complete: true });
    const project = /^\/v1\/projects\/([a-z]+)\/agents$/.exec(route);
    if (project) return ok({ items: DATA.agents.filter((a) => a.projects.includes(project[1])).map((a) => ({ id: a.id, name: a.name, owner: a.owner,
      owner_display_name: a.owner_display_name, enabled: a.enabled, last_seen_at: a.last_seen_at, coordinator: null })) });
    const past = /^\/v1\/agents\/(agt_\d+)\/history$/.exec(route);
    if (past) return ok({ agent: past[1], project: null, items: DATA.history, total: DATA.history.length, omitted: 0, notes: [] });
  }
  out.unexpected.push(method + ' ' + path);
  return Promise.resolve({ status: 404, data: { error: { code: 'not_found', message: 'Not in the stub' } } });
}

// The line boxes of a chip's own text, and whether it ends inside `within` (as test_agents_636_look measures it).
function chipBox(chip, within) {
  const own = Array.from(chip.childNodes).find((n) => n.nodeType === 3 && n.textContent.trim());
  const range = document.createRange(); range.selectNodeContents(own || chip);
  const c = chip.getBoundingClientRect(), k = within.getBoundingClientRect();
  return { text: text(chip), lines: new Set(Array.from(range.getClientRects()).map((r) => Math.round(r.top))).size,
    inside: c.right <= k.right + 0.5 && c.left >= k.left - 0.5 };
}
function common() {
  const wrap = one('.agent-table-wrap'), table = one('.agent-table'), page = document.documentElement;
  out.viewport = { width: innerWidth, height: innerHeight };
  out.page = { scrollWidth: page.scrollWidth, clientWidth: page.clientWidth };
  out.ids = ids();
  out.chips = all('.agent-table td .chip').filter(shown).map((chip) => chipBox(chip, chip.closest('td')));
  out.tableFits = { table: box(table).width, wrap: wrap.clientWidth };
  out.columns = all('td', rows()[0]).filter(shown).map((td) => td.className);
  out.query = hashQuery();
  out.count = text(one('[data-agent-count="top"]'));
  out.dialogs = all('dialog[open]').length;
}
function readDefault() {
  out.attentionLabels = DATA.labels;
  out.disabledChips = all('.agent-table td.col-state .chip').filter((chip) => text(chip) === 'Disabled').length;
  out.sorted = all('.agent-table th[aria-sort]').filter((th) => th.getAttribute('aria-sort') !== 'none')
    .map((th) => [one('[data-sort]', th).getAttribute('data-sort'), th.getAttribute('aria-sort')]);
  out.expiry = Object.fromEntries(all('.agent-table [data-expiry-warning]').map((chip) => [chip.getAttribute('data-expires-soon'),
    [chip.getAttribute('data-expiry-warning'), chip.classList.contains('crit') ? 'crit' : chip.classList.contains('warn') ? 'warn' : '', text(chip)]]));
  out.roles = Object.fromEntries(rows().map((tr) => {
    const role = one('[data-agent-role]', tr);
    return [tr.getAttribute('data-agent'), { role: text(role), cell: text(one('td.col-projects', tr)) }];
  }));
  out.panels = all('[data-agent-panel]').length;
}
// The header keeps its place at the top of the wrap while the rows pass under it. The scroll is put back.
async function readSticky() {
  const wrap = one('.agent-table-wrap'), heads = all('.agent-table thead th').filter(shown), first = rows()[0];
  const rowTop = first.getBoundingClientRect().top;
  wrap.scrollTop = 240;
  await wait(60);
  const top = wrap.getBoundingClientRect().top + wrap.clientTop;
  const name = one('.agent-table thead th.col-name').getBoundingClientRect();
  const hit = document.elementFromPoint(name.left + name.width / 2, name.top + name.height / 2);
  out.sticky = { room: wrap.scrollHeight - wrap.clientHeight, scrolled: wrap.scrollTop, rowMoved: round(rowTop - first.getBoundingClientRect().top),
    offsets: heads.map((th) => round(th.getBoundingClientRect().top - top)), heights: heads.map((th) => round(th.getBoundingClientRect().height)),
    onTop: Boolean(hit && hit.closest('thead')), backgrounds: [...new Set(heads.map((th) => getComputedStyle(th).backgroundColor))] };
  wrap.scrollTop = 0;
  await wait(60);
}
async function openByCell() {
  const table = one('.agent-table'), wrap = one('.agent-table-wrap');
  const cell = one('tr[data-agent="' + S.open + '"] td.' + S.cell);
  cell.scrollIntoView({ block: 'nearest' });
  await wait(100);
  const place = () => ({ table: box(one('.agent-table')), wrap: box(one('.agent-table-wrap')), rows: rows().length, scrollY: round(scrollY), wrapTop: wrap.scrollTop });
  out.before = place();
  const r = cell.getBoundingClientRect();
  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  out.hitCell = Boolean(hit && cell.contains(hit));
  (out.hitCell ? hit : cell).click();
  await until('the side panel', () => one('[data-agent-panel="' + S.open + '"]'));
  await until('its history', () => one('[data-agent-panel] .agent-history li'));
  await wait(100);
  out.after = place();
  out.sameTable = one('.agent-table') === table;
}
function readPanel() {
  const panels = all('[data-agent-panel]'), panel = panels[0];
  const open = one('tr[data-agent="' + S.open + '"]'), other = rows().find((tr) => tr !== open);
  const paint = (tr) => getComputedStyle(one('td.col-name', tr)).backgroundColor;
  const claims = one('[data-panel-claims="' + S.open + '"]', panel);
  const limit = claims && one('[data-claim-limit]', claims);
  const hidden = one('[data-hidden-by-filter]', panel);
  const buttons = all('button', panel).filter(shown);
  out.panel = {
    count: panels.length, id: panel.getAttribute('data-agent-panel'), box: box(panel), position: getComputedStyle(panel).position,
    fits: { scrollWidth: panel.scrollWidth, clientWidth: panel.clientWidth },
    openRows: all('.agent-table tr.open').map((tr) => tr.getAttribute('data-agent')),
    currentRows: all('.agent-table tr[aria-current="true"]').map((tr) => tr.getAttribute('data-agent')),
    expandedRows: all('.agent-table [data-open-row][aria-expanded="true"]').map((b) => b.getAttribute('data-open-row')),
    paints: [paint(open), paint(other)],
    claims: claims ? Object.fromEntries(all('li[data-claim-count]', claims).map((li) => [li.getAttribute('data-claim-count'), text(li)])) : null,
    claimLimit: limit ? limit.getAttribute('data-claim-limit') + ' ' + text(limit) : null,
    claimsNone: all('[data-claims-none]', panel).length, claimsTruncated: all('[data-claims-truncated]', panel).length,
    hiddenByFilter: hidden ? shown(hidden) : null,
    copyResume: buttons.some((b) => b.getAttribute('aria-label') === 'Copy the resume prompt'),
    extend: buttons.filter((b) => b.hasAttribute('data-extend')).length,
    revoke: buttons.filter((b) => text(b) === 'Revoke').length,
    issue: buttons.some((b) => text(b) === 'Save and issue a new secret'),
    oldKeys: all('[data-old-key]', panel).map((li) => li.getAttribute('data-old-key')).sort(),
    notes: text(one('[data-machine-notes]', panel)), folder: text(one('.resume code.path', panel)),
    history: all('.agent-history li', panel).length,
    headChips: all('.agent-head > .chip', panel).map((chip) => chipBox(chip, chip.closest('.agent-card'))),
  };
}
async function applyFilters() {
  for (const key of ['project', 'status']) {
    const select = one('select[data-agent-filter="' + key + '"]');
    select.value = S.filters[key];
    if (select.value !== S.filters[key]) throw new Error('the ' + key + ' filter does not offer ' + S.filters[key]);
    select.dispatchEvent(new Event('change', { bubbles: true }));
    await wait(100);
  }
  const search = one('input[data-filter="agents"]');
  search.value = S.filters.q;
  search.dispatchEvent(new Event('input', { bubbles: true }));
  await until('the search in the URL', () => hashQuery().q === S.filters.q);
  await wait(100);
}
function readFiltered() {
  out.showing = text(one('[data-showing]'));
  out.hiddenBy = Object.fromEntries(all('[data-agent-pages="top"] [data-hidden-by]').map((span) => [span.getAttribute('data-hidden-by'),
    Number((/(\d+) hidden by/.exec(text(span)) || [])[1])]));
  out.panels = all('[data-agent-panel]').length;
}

try {
  const { start } = await import('@@JS@@/app.js');
  const { ATTENTION } = await import('@@JS@@/views/agents.js');
  DATA.labels = Object.values(ATTENTION).map(([label]) => label);
  // No storage: nothing remembered from another run chooses a project.
  await start(document.getElementById('app'), { transport, storage: null });
  await until(DATA.agents.length + ' rows', () => rows().length === DATA.agents.length);
  await wait(200);
  if (S.open) await openByCell();
  if (S.filters) await applyFilters();
  common();
  if (S.longOwner) {
    const line = one('[data-ending-soon]');
    const tick = one('button', line);
    tick.scrollIntoView({block: 'center'});
    const r = tick.getBoundingClientRect();
    out.hasOwner = text(line).includes(S.longOwner);
    out.reachable = r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight
      && document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === tick;
    tick.click();
    out.ticked = all('[data-select]:checked').map(e => e.getAttribute('data-select'));
  }
  if (S.name === 'default') { readDefault(); if (DATA.measure) await readSticky(); }
  if (S.open) readPanel();
  if (S.filters) readFiltered();
} catch (error) {
  out.errors.push(String(error && error.stack || error).slice(0, 800));
}
if (DATA.measure) document.title = 'MEASURE' + JSON.stringify(out);
else if (out.errors.length) {
  // A picture of a page that failed says so.
  const note = document.createElement('pre');
  note.textContent = 'CAPTURE FAILED\n' + out.errors.join('\n');
  document.body.prepend(note);
}
</script></body></html>'''


def harness_page(chosen, measure=True):
    """The page of one scenario, as text. ``measure``: write what was read into the title; else leave it for a picture."""
    history = [{'at': iso(-20), 'kind': 'credential issued', 'action': 'agents.credentials.issued', 'by': OWNERS[ME], 'credential': 'cred_02_c',
                'label': 'invented key c'},
               {'at': iso(-90), 'kind': 'credential extended', 'action': 'agents.credentials.extended', 'by': OWNERS[ME],
                'credential': 'cred_02_a', 'label': 'invented key a'},
               {'at': iso(-148), 'kind': 'created', 'action': 'agents.created', 'by': OWNERS[ME]}]
    data = {'scenario': chosen, 'measure': measure, 'agents': roster(), 'history': history,
            'me': {'id': ME, 'username': 'tamsin', 'display_name': OWNERS[ME], 'superuser': True},
            'accounts': [{'id': uid, 'username': name.split()[0].lower(), 'display_name': name, 'superuser': uid == ME, 'disabled': False}
                         for uid, name in OWNERS.items()],
            'projects': [{'id': pid, 'name': name, 'role': 'superuser', 'archived': False, 'members': list(OWNERS)}
                         for pid, name in PROJECTS.items()]}
    if chosen.get('longOwner'):
        data['me']['superuser'] = False
        for agent in data['agents']:
            if agent['owner'] == OWNER_IDS[1]:
                agent['owner_display_name'] = chosen['longOwner']
    page = PAGE
    for mark, value in (('@@CSS@@', CSS.as_uri()), ('@@JS@@', JS.as_uri()), ('@@NOW@@', str(int(NOW.timestamp() * 1000))),
                        ('@@DATA@@', json.dumps(data).replace('<', '\\u003c'))):
        page = page.replace(mark, value)
    return page


def framed(page, width, height):
    """A page beside ``page`` that shows it in a frame of exactly ``width`` by ``height``, for a browser whose window cannot
    be that narrow: Chrome's own headless mode stops at 500 px. The frame's title becomes the page's."""
    outer = page.with_name('framed.html')
    outer.write_text('''<!doctype html><html style="color-scheme: light dark"><head><meta charset="utf-8"><title></title>
<style>html, body { margin: 0; overflow: hidden } iframe { border: 0; display: block; width: %dpx; height: %dpx }</style></head>
<body><iframe src="%s"></iframe><script>
const timer = setInterval(() => {
  const title = document.querySelector('iframe').contentDocument.title;
  if (title.startsWith('MEASURE')) { clearInterval(timer); document.title = title; }
}, 20);
</script></body></html>''' % (width, height, page.as_uri()), encoding='utf-8')
    return outer


def run_browser(browser, chosen, shot=None):
    """Load the scenario's page once. Without ``shot``: what it measured. With ``shot``: the picture at that path."""
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / 'agents597.html'
        page.write_text(harness_page(chosen, measure=shot is None), encoding='utf-8')
        if not shot:
            page = framed(page, chosen['width'], chosen['height'])
        args = [browser, '--headless', '--no-sandbox', '--disable-gpu', '--allow-file-access-from-files', '--hide-scrollbars',
                '--force-device-scale-factor=1', '--lang=en-US', '--window-size=%d,%d' % (chosen['width'], chosen['height']),
                '--virtual-time-budget=30000']
        args += ['--screenshot=' + str(shot), page.as_uri()] if shot else ['--dump-dom', page.as_uri()]
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, env=dict(os.environ, TZ='UTC'))
    stdout, stderr = proc.stdout.decode('utf-8', 'replace'), proc.stderr.decode('utf-8', 'replace')
    if shot:
        if not Path(str(shot)).is_file():
            raise AssertionError('no screenshot was written (rc %s): %s' % (proc.returncode, stderr[-600:]))
        return None
    found = re.search(r'<title>(MEASURE.*?)</title>', stdout, re.S)
    if not found:
        raise AssertionError('measurement did not run (rc %s): %s %s' % (proc.returncode, stdout[:300], stderr[-600:]))
    return json.loads(html.unescape(found.group(1))[len('MEASURE'):])


def png_size(path):
    with open(str(path), 'rb') as handle:
        head = handle.read(24)
    if len(head) < 24 or head[:8] != b'\x89PNG\r\n\x1a\n':
        raise AssertionError('%s is not a PNG' % path)
    return struct.unpack('>II', head[16:24])


def capture(browser, chosen, folder):
    """Write the scenario's picture into ``folder`` and return its path. An earlier picture never stands in for it."""
    folder = Path(str(folder)).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / chosen['shot']
    if target.exists():
        target.unlink()
    run_browser(browser, chosen, shot=target)
    size = png_size(target)
    if size != (chosen['width'], chosen['height']):
        raise AssertionError('%s is %dx%d, not %dx%d' % ((target.name,) + size + (chosen['width'], chosen['height'])))
    return target


# ---------- the checks ----------

def problems(chosen, data):
    """Everything the measured page has wrong, as sentences; empty when it is right."""
    found = []

    def same(what, wanted, got):
        if wanted != got:
            found.append('%s: wanted %r, got %r' % (what, wanted, got))

    def true(what, value, detail=None):
        if not value:
            found.append(what if detail is None else '%s: %r' % (what, detail))

    if data['errors']:
        return ['the page failed: ' + e for e in data['errors']]        # the rest was not read
    items = roster()
    by_id = dict((a['id'], a) for a in items)

    # Every scenario.
    same('viewport width (a browser with a minimum window width cannot measure this)', chosen['width'], data['viewport']['width'])
    true('the page scrolls sideways', data['page']['scrollWidth'] <= data['page']['clientWidth'], data['page'])
    true('no chip was measured', data['chips'])
    same('chips on more than one line or outside their cell', [], [c for c in data['chips'] if c['lines'] != 1 or not c['inside']])
    same('requests the stub does not know', [], data['unexpected'])
    same('reads of the agents list', 1, data['requests'].count('GET /v1/agents'))
    same('open dialogs', 0, data['dialogs'])
    histories = [r for r in data['requests'] if r.endswith('/history')]
    same('history reads', ['GET /v1/agents/%s/history' % chosen['open']] if chosen.get('open') else [], histories)

    if not chosen.get('filters'):
        same('row order', [a['id'] for a in in_default_order(items)], data['ids'])
        same('rows', 30, len(data['ids']))
        same('count line', '30 agents', data['count'])

    if chosen['name'] == 'default':
        same('URL query of an untouched page', {}, data['query'])
        same('sorted column', [['expires', 'ascending']], data['sorted'])
        same('open panels', 0, data['panels'])
        same('columns', 9, len(data['columns']))
        texts = set(c['text'] for c in data['chips'])
        same('attention states with no chip in the table', [], [label for label in data['attentionLabels'] if label not in texts])
        same('Disabled chips', len(DISABLED), data['disabledChips'])
        shown = {'urgent': ['urgent', 'crit', 'urgent'], 'warning': ['warning', 'warn', 'soon']}
        same('expiry chips', dict((a['id'], shown[warning_of(a)]) for a in items if warning_of(a)), data['expiry'])
        for agent in items:
            cell = data['roles'][agent['id']]
            granted = [c['project'] for c in agent['coordinates']]
            names = ', '.join(PROJECTS[p] + (' (coordinator)' if p in granted else '') for p in agent['projects'])
            true('projects of %s' % agent['id'], cell['cell'].startswith(names), cell)
            same('role of %s' % agent['id'], None if granted else agent['role'], cell['role'])
        sticky = data['sticky']
        true('the table wrap has nothing to scroll', sticky['room'] >= 240, sticky)
        same('scroll of the table wrap', 240, sticky['scrolled'])
        true('the rows did not move under the header', abs(sticky['rowMoved'] - 240) <= 1, sticky)
        true('the header left the top of the scrolled wrap', sticky['offsets'] and all(abs(o) <= 1.5 for o in sticky['offsets']), sticky)
        true('the header has no height', all(h > 0 for h in sticky['heights']), sticky)
        true('a row covers the header', sticky['onTop'], sticky)
        true('rows show through the header', not set(sticky['backgrounds']) & {'rgba(0, 0, 0, 0)', 'transparent'}, sticky)

    if chosen.get('open'):
        aid, agent, panel = chosen['open'], by_id[chosen['open']], data['panel']
        true('the click point was not in the cell', data['hitCell'])
        same('the table, its wrap, the row count and the scroll, before and after opening', data['before'], data['after'])
        true('the table was built again', data['sameTable'])
        same('URL query', {'agent': aid}, data['query'])
        same('panels', (1, aid), (panel['count'], panel['id']))
        same('highlighted rows', ([aid], [aid], [aid]), (panel['openRows'], panel['currentRows'], panel['expandedRows']))
        true('the open row looks like the others', panel['paints'][0] != panel['paints'][1], panel['paints'])
        same('panel position', 'fixed', panel['position'])
        same('panel width', min(520, chosen['width']), panel['box']['width'])
        same('panel right edge', chosen['width'], round(panel['box']['left'] + panel['box']['width'], 2))
        counts = agent['attention']['counts']
        wanted = dict((k, counts[k]) for k in PANEL_COUNTS if counts[k])
        same('claim counts', sorted(wanted), sorted(panel['claims'] or {}))
        for name, line in sorted((panel['claims'] or {}).items()):
            true('the %s count is not %s' % (name, wanted.get(name)), re.search(r'\b%s\b' % wanted.get(name), line), line)
        true('the claim limit is not in the panel', re.search(r'\b%d\b' % agent['claim_limit'], panel['claimLimit'] or ''), panel['claimLimit'])
        same('"no claims" and "not all read" notes', (0, 0), (panel['claimsNone'], panel['claimsTruncated']))
        same('whether "Hidden by current filter" is shown', False, panel['hiddenByFilter'])
        true('no Copy for the resume prompt', panel['copyResume'])
        true('no visible Extend', panel['extend'] >= 1)
        true('no visible Revoke', panel['revoke'] >= 1)
        true('no visible "Save and issue a new secret"', panel['issue'])
        same('old keys', ['cred_02_a', 'cred_02_b'], panel['oldKeys'])
        true('the note is not in the panel', agent['notes'] in (panel['notes'] or ''), panel['notes'])
        true('the machine is not in the panel', agent['machine'] in (panel['notes'] or ''), panel['notes'])
        same('folder', agent['working_directory'], panel['folder'])
        same('history rows', 3, panel['history'])
        same('state chips in the panel head on more than one line or outside the card', [],
             [c for c in panel['headChips'] if c['lines'] != 1 or not c['inside']])
        same('state chips in the panel head', 1, len(panel['headChips']))
        if chosen['width'] <= 640:
            same('columns', ['col-select', 'col-name', 'col-expires', 'col-state'], data['columns'])
            true('the table is wider than its wrap', data['tableFits']['table'] <= data['tableFits']['wrap'] + 1, data['tableFits'])
        else:
            same('columns', 9, len(data['columns']))

    if chosen.get('filters'):
        project, status, search = FILTERS['project'], FILTERS['status'], FILTERS['q']
        kept = matching(items, project, status, search)
        same('filtered rows', [a['id'] for a in in_default_order(kept)], data['ids'])
        same('URL query', FILTERS, data['query'])
        same('count line', '%d of 30 agents shown' % len(kept), data['count'])
        for part in ('Showing:', 'in ' + PROJECTS[project], 'status: Has feedback to act on'):
            true('the Showing line does not say %r' % part, part in (data['showing'] or ''), data['showing'])
        same('rows hidden by each filter', {
            'the Project filter (%s)' % PROJECTS[project]: len(matching(items, None, status, search)) - len(kept),
            'the Status filter (Has feedback to act on)': len(matching(items, project, None, search)) - len(kept),
            'the search': len(matching(items, project, status, None)) - len(kept)}, data['hiddenBy'])
        same('open panels', 0, data['panels'])
    return found


def remarks(chosen, data):
    """What is worth knowing and is not a check."""
    notes = []
    fits = data.get('tableFits')
    if fits and fits['table'] > fits['wrap'] + 1:
        notes.append('the table (%s px) is wider than its wrap (%s px): its last columns need a sideways scroll' % (fits['table'], fits['wrap']))
    panel = (data.get('panel') or {}).get('fits')
    if panel and panel['scrollWidth'] > panel['clientWidth']:
        notes.append('the side panel scrolls sideways (%s px in %s px)' % (panel['scrollWidth'], panel['clientWidth']))
    return notes


@unittest.skipUnless(find_browser(), 'no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)')
class AgentsPageMeasured(unittest.TestCase):
    maxDiff = None

    def check(self, name):
        chosen = scenario(name)
        data = run_browser(find_browser(), chosen)
        self.assertEqual([], problems(chosen, data))
        folder = os.environ.get(SHOTS_ENV)
        if folder:
            capture(find_browser(), chosen, folder)

    def test_long_owner_390(self):
        chosen = dict(name='long-owner', width=390, height=844, longOwner='Brook' * 40)
        data = run_browser(find_browser(), chosen)
        self.assertEqual([], data['errors'])
        self.assertEqual(390, data['viewport']['width'])
        self.assertLessEqual(data['page']['scrollWidth'], data['page']['clientWidth'])
        self.assertTrue(data['hasOwner'])
        self.assertTrue(data['reachable'])
        self.assertEqual(['agt_02', 'agt_13'], sorted(data['ticked']))

    def test_thirty_agents_by_default_1280(self):
        self.check('default')

    def test_a_click_on_a_cell_opens_the_panel_and_the_table_stays_1280(self):
        self.check('selected')

    def test_filtered_1280(self):
        self.check('filtered')

    def test_a_click_on_a_cell_opens_the_panel_and_the_table_stays_375(self):
        self.check('selected-phone')


if __name__ == '__main__':
    unittest.main()
