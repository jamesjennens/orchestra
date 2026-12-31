// kittrial-5bb.630: the Agents table's logic, kept free of the DOM so each rule is tested on its own.
// Reading the whole list, sorting, which keys are superseded, which keys a bulk action touches, and how a batch of
// per-key requests runs. Every request goes through the existing routes (GET /v1/agents, POST .../extend,
// POST .../revoke); nothing here widens what the server lets the caller read or do.

export const LIST_PAGE = 100;        // the route's MAX_PAGE (http_service.py); a larger limit is refused 422
export const LIST_MAX_PAGES = 20;    // 2000 agents; past that the page says the list is clipped
export const SEARCH_QUERY_MS = 250;  // the search's write to the URL waits this long, as the task search does (views/project.js)
export const IN_USE_HOURS = 24;      // an older working key used this recently may be on another machine
export const CLOCK_SLACK_MS = 5 * 60000;  // the server's clock may be this far ahead of the browser's

const credentialsOf = (raw) => (raw && Array.isArray(raw.credentials) ? raw.credentials.filter((c) => c && typeof c === 'object') : []);
// An older service sends no `working`: then a credential that is not revoked counts.
export const works = (c) => !c.revoked && !c.suspended && (c.working === undefined || Boolean(c.working));
const sameScopes = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((s) => b.includes(s));
// A moment as the service sends it (codexrev M1): last_used is epoch SECONDS (a number); created_at and expires_at
// are ISO strings. Either becomes epoch milliseconds, or null when absent or unreadable.
export function momentOf(value) {
  if (typeof value === 'number') return Math.abs(value) <= 8.64e12 ? value * 1000 : null;
  if (typeof value !== 'string' || !value) return null;
  const t = Date.parse(value);
  return Number.isFinite(t) ? t : null;
}
// The same moment as an ISO string, for display (time() takes ISO).
export function isoOf(value) {
  const t = momentOf(value);
  return t === null ? null : new Date(t).toISOString();
}
const stamp = momentOf;

export function signInState(c, now = Date.now()) {
  if (c.revoked) return 'revoked';
  if (c.suspended) return 'suspended';
  if (!works(c)) return 'ended';
  if (c.last_used == null) return 'never';
  const used = stamp(c.last_used);
  if (used === null || used > now + CLOCK_SLACK_MS) return 'unknown';
  return now - used < IN_USE_HOURS * 3600000 ? 'in-use' : 'idle';
}

// Mirror http_authority.has_ordinary_scopes. Unknown and malformed lists fail closed.
export const FENCED_SCOPES = new Set(['rooms', 'interview']);
export const ORDINARY_SCOPES = new Set(['read', 'tasks', 'records', 'checkpoints', 'reviews', 'feedback', 'proposals', 'nudges', 'verify']);
export function canExtendScope(c) {
  return Array.isArray(c.scopes) && c.scopes.length > 0
    && c.scopes.every(s => !FENCED_SCOPES.has(s) && ORDINARY_SCOPES.has(s));
}

// The whole list the caller may read: limit 100 pages, following next_cursor. The cursor is an offset, so a page may
// repeat a row another write moved (http_auth.py agents listing): rows are kept once, by id, and the result says when
// fewer arrived than the server's total, or when the page cap stopped the walk.
export async function loadAllAgents(api, { unconfirmed = false, maxPages = LIST_MAX_PAGES } = {}) {
  const byId = new Map();
  let cursor = null, total = null, pages = 0, clipped = false, last = null, incomplete = false;
  do {
    if (pages >= maxPages) { clipped = true; break; }
    last = await api.agents({ limit: LIST_PAGE, cursor, unconfirmed: unconfirmed ? 'true' : 'false' });
    pages += 1;
    for (const item of (last && Array.isArray(last.items) ? last.items : [])) if (item && item.id && !byId.has(item.id)) byId.set(item.id, item);
    if (last && typeof last.total === 'number') total = last.total;
    // kittrial-5bb.592 r5 (PM e): a page the server read the slower, full way says complete:false; any one says so.
    if (last && last.complete === false) incomplete = true;
    cursor = last && last.next_cursor ? last.next_cursor : null;
  } while (cursor);
  const items = [...byId.values()];
  return { items, total: total === null ? items.length : total, pages, clipped, short: total !== null && items.length < total,
    multipleOwners: last && typeof last.multiple_owners === 'boolean' ? last.multiple_owners : null,
    extendAllExpiring: last && typeof last.extend_all_expiring === 'boolean' ? last.extend_all_expiring : null,
    credentialWarningsOff: Boolean(last && last.credential_warnings_off === true),
    complete: incomplete ? false : (last && typeof last.complete === 'boolean' ? last.complete : undefined) };
}

// Superseded keys (the plan's definition, with C1 of the VERIFIED conditions):
//   (a) not revoked and not working (expired, or its raw deadline passed);
//   (b) not revoked, working, and the agent has a NEWER working key with the SAME scopes.
// Keys with different scopes are kept on purpose (a [nudges] carrier key beside a work key): never (b). The newest
// working key of each scope set is never superseded. A (b) key used within IN_USE_HOURS is listed as in use, unticked.
export function supersededKeys(raw, now = Date.now()) {
  const keys = credentialsOf(raw).filter((c) => !c.revoked);
  const working = keys.filter(works);
  const out = [];
  for (const c of keys) {
    if (!works(c)) { out.push({ credential: c, state: signInState(c, now), kind: 'a', inUse: false, ticked: !c.suspended }); continue; }
    const created = stamp(c.created_at);
    const newer = working.filter((n) => n !== c && sameScopes(n.scopes, c.scopes) && created !== null
      && stamp(n.created_at) !== null && stamp(n.created_at) > created);
    if (!newer.length) continue;
    const state = signInState(c, now);
    const inUse = state === 'in-use';
    const uncertain = state === 'unknown';
    // codexrev M4: the key this revoke keeps, the newest working key of the same scopes. The revoke sends it and the
    // server verifies it under its lock, so a key that stopped working meanwhile refuses the revoke (409).
    const keep = newer.reduce((best, n) => (stamp(n.created_at) > stamp(best.created_at) ? n : best));
    out.push({ credential: c, kind: 'b', state, inUse, uncertain, ticked: !inUse && !uncertain, keep: keep.id });
  }
  return out;
}

// The newest working key of each scope set: what a revoke batch must never contain (a defence in depth; the route
// cannot tell).
export function newestWorkingKeys(raw) {
  const best = new Map();
  for (const c of credentialsOf(raw).filter((k) => !k.revoked && works(k))) {
    const key = JSON.stringify(Array.isArray(c.scopes) ? [...c.scopes].sort() : []);
    const have = best.get(key);
    if (!have || (stamp(c.created_at) || 0) > (stamp(have.created_at) || 0)) best.set(key, c);
  }
  return [...best.values()].map((c) => c.id);
}

// Dead keys first (C2): each revoke prunes dead keys beyond five, so revoking the dead ones first keeps a later
// request in the batch from finding its key already gone. A 404 for a key of the set still counts as done.
// The keys a "Revoke old keys" batch may send (codexrev M2): a fresh read is never allowed to WIDEN what the reader
// confirmed. A key is in the batch only if it was shown in the panel and is ticked there; a key the fresh read finds
// in use is in it only if it was shown as in use AND the reader ticked it themselves. A key the panel never showed
// (new since) is never in it. `shown` maps credential id -> { checked, explicit, inUse } as the panel displayed it.
export function revokeSelection(fresh, shown) {
  return (fresh || []).filter((e) => {
    const s = shown.get(e.credential.id);
    if (!s || s.checked !== true) return false;
    if (e.state === 'suspended' && !(s.state === 'suspended' && s.explicit)) return false;
    if (e.uncertain && !(s.uncertain && s.explicit)) return false;
    if (e.inUse && !(s.inUse && s.explicit)) return false;
    return true;
  });
}

export function revokeOrder(entries) {
  return [...entries].sort((x, y) => (x.kind === y.kind ? 0 : x.kind === 'a' ? -1 : 1));
}

// The keys a bulk extend touches. 'selected': every working key of the ticked rows. 'expiring': every working key
// the server marks expires_soon, among the rows shown.
function extendCandidates(agents, mode) {
  const out = [];
  for (const raw of agents || []) {
    if (raw.enabled === false) continue;
    for (const c of credentialsOf(raw)) {
      if (!works(c)) continue;
      if (mode === 'expiring' && !c.expires_soon) continue;
      out.push({ agent: raw, credential: c });
    }
  }
  return out;
}

export function extendTargets(agents, mode) {
  return extendCandidates(agents, mode).filter(t => canExtendScope(t.credential));
}

// Count keys, not rows. Only the manageable subset goes to either bulk action.
export function expiringSummary(shown, filtered, manages, extended) {
  const targets = [], others = [];
  const hidden = extendTargets(filtered.filter(manages), 'expiring').filter(t => !extended.has(t.credential.id)).length;
  const replacements = new Map();
  let blocked = 0, first = null, urgent = false;
  for (const t of extendCandidates(shown, 'expiring')) {
    if (extended.has(t.credential.id)) continue;
    const allowed = canExtendScope(t.credential);
    if (!allowed && !manages(t.agent)) continue;
    if (t.credential.expiry_warning === 'urgent') urgent = true;
    if (!allowed) {
      if (!replacements.has(t.agent)) replacements.set(t.agent, []);
      replacements.get(t.agent).push(t.credential);
      blocked++;
      continue;
    }
    if (!manages(t.agent)) { others.push(t); continue; }
    targets.push(t);
    const end = stamp(t.credential.expires_at);
    if (end !== null && (first === null || end < first)) first = end;
  }
  return { targets, others, first, hidden, blocked, replacements, urgent };
}

// One request per key, in sequence. A refusal is recorded and the batch goes on, except 401/403, which would refuse
// every remaining key the same way: the batch stops there and says so. For a revoke, 404 means the key is already
// gone (pruned by an earlier revoke of this batch): done.
export async function runBatch(entries, call, { kind = 'extend', onProgress = null } = {}) {
  const results = [];
  let stopped = null;
  for (const entry of entries) {
    // Each request is one locked save of the whole state: about 2 s on a 3 MB state (kittrial-5bb.630 C3), so a
    // batch of 30 takes about a minute. The caller shows where it is.
    if (onProgress && !stopped) onProgress(results.length + 1, entries.length, entry);
    if (stopped) { results.push({ entry, state: 'not-sent' }); continue; }
    try {
      const answer = await call(entry);
      results.push({ entry, state: 'done', answer });
    } catch (error) {
      const status = error && error.status;
      if (kind === 'revoke' && status === 404) { results.push({ entry, state: 'done', gone: true }); continue; }
      const unanswered = status === 0 || (status >= 500 && status < 600 && status !== 501);
      results.push({ entry, state: unanswered ? 'unanswered' : 'refused', status, code: error?.code, message: error?.message || 'Request failed' });
      if (status === 401 || status === 403) stopped = { status, message: (error && error.message) || '' };
    }
  }
  const count = (s) => results.filter((r) => r.state === s).length;
  return { results, done: count('done'), refused: count('refused'), unanswered: count('unanswered'), notSent: count('not-sent'), stopped };
}

// Sorting. Each column reads one value; a missing value sorts last either way. Ties fall back to the name.
const name = (a) => String(a.display_name || a.name || '').toLowerCase();
export function soonestExpiry(raw) {
  const times = credentialsOf(raw).filter(works).map((c) => stamp(c.expires_at)).filter((t) => t !== null);
  return times.length ? Math.min(...times) : null;
}
export function endDate(c, now = Date.now()) {
  const end = stamp(c.expires_at);
  return end !== null && end <= now ? end : null;
}
export function latestEnd(raw) {
  const keys = credentialsOf(raw);
  if (keys.some(c => works(c) || (c.suspended && !c.revoked))) return null;
  const ends = keys.filter(c => !c.revoked).map(c => endDate(c)).filter(t => t !== null);
  return ends.length ? Math.max(...ends) : null;
}
// kittrial-5bb.597: State sorts by what needs the reader first, never by the server's words. Both the server's states
// and the prototype's flat words are here; a state this page does not know reads as idle, as attentionOf does. A
// disabled agent comes after every enabled one.
export const STATE_RANK = { 'not-awake': 0, error: 1, 'changes-requested': 2, feedback: 2, blocked: 3, unknown: 4, 'not-computed': 4,
  working: 5, 'waiting-review': 6, 'waiting-integration': 6, waiting: 6, idle: 7 };
const DISABLED_RANK = 10;
function stateRank(a) {
  const state = (a.attention && a.attention.state) || a.attention;
  const rank = typeof state === 'string' && Object.prototype.hasOwnProperty.call(STATE_RANK, state) ? STATE_RANK[state] : STATE_RANK.idle;
  return rank + (a.enabled === false ? DISABLED_RANK : 0);
}
export const SORT_KEYS = {
  name: (a) => name(a),
  owner: (a) => String(a.owner_display_name || a.owner || '').toLowerCase(),
  projects: (a) => (Array.isArray(a.projects) ? a.projects.length : 0),
  machine: (a) => (typeof a.machine === 'string' && a.machine ? a.machine.toLowerCase() : null),
  seen: (a) => stamp(a.last_seen_at),
  expires: soonestExpiry,
  keys: (a) => credentialsOf(a).filter(works).length,
  state: (a) => stateRank(a),
};
// `machineVisible` says which rows show their machine: a row that shows — sorts as having none, so the order never
// tells a value the row hides (kittrial-5bb.597, Q5).
export function sortAgents(items, column = 'expires', direction = 'ascending', { machineVisible = () => true } = {}) {
  const key = SORT_KEYS[column] || SORT_KEYS.expires;
  const read = column === 'machine' ? (a) => (machineVisible(a) ? key(a) : null) : key;
  const sign = direction === 'descending' ? -1 : 1;
  return [...(items || [])].sort((x, y) => {
    let a = read(x), b = read(y);
    let directionSign = sign;
    // Only live dates change direction. Among the rest, recent ends precede older ends and dashes.
    if (key === soonestExpiry && a === null && b === null) {
      a = latestEnd(x);
      b = latestEnd(y);
      directionSign = -1;
    }
    if (a === null && b !== null) return 1;
    if (b === null && a !== null) return -1;
    if (a !== null && b !== null && a !== b) return (a < b ? -1 : 1) * directionSign;
    return name(x) < name(y) ? -1 : name(x) > name(y) ? 1 : 0;
  });
}

// kittrial-5bb.597: the page's state in its URL. The filters keep their own rules (agentFilterQuery); the search, the
// sort and the open agent are written beside them by this one function, so no write drops another's part.
export const DEFAULT_SORT = Object.freeze({ column: 'expires', direction: 'ascending' });
export function readAgentSort(query) {
  const get = (k) => (query && typeof query.get === 'function' ? query.get(k) : null);
  const column = get('sort'), direction = get('dir');
  if (!column || !Object.prototype.hasOwnProperty.call(SORT_KEYS, column)) return { ...DEFAULT_SORT };
  return { column, direction: direction === 'descending' ? 'descending' : 'ascending' };
}
export function agentsPageQuery({ filters = {}, search = '', sort = DEFAULT_SORT, agent = null } = {}) {
  const q = { ...filters };
  const text = String(search || '').trim();
  if (text) q.q = text;
  if (sort.column !== DEFAULT_SORT.column || sort.direction !== DEFAULT_SORT.direction) { q.sort = sort.column; q.dir = sort.direction; }
  if (agent) q.agent = agent;
  return q;
}
// Which row a key moves to from row `index` of `count`; null for a key that moves nowhere.
export function rowTarget(key, index, count) {
  if (!count || index < 0) return null;
  if (key === 'ArrowDown') return Math.min(index + 1, count - 1);
  if (key === 'ArrowUp') return Math.max(index - 1, 0);
  if (key === 'Home') return 0;
  if (key === 'End') return count - 1;
  return null;
}
