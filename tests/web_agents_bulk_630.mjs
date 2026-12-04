// kittrial-5bb.630: the Agents table's logic (web/js/agentsBulk.js) under Node, with stubbed reads and requests.
// argv: agentsBulk.js URL. Prints one JSON object of observations; tests/test_agents_bulk_630.py asserts on it.
const [bulkUrl] = process.argv.slice(2);
const out = { errors: {} };
async function section(name, fn) { try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 400); } }
const bulk = await import(bulkUrl);

const NOW = Date.parse('2026-12-02T12:00:00Z');
const at = (hours) => new Date(NOW - hours * 3600 * 1000).toISOString();
const key = (id, extra) => ({ id, revoked: false, working: true, scopes: ['tasks'], created_at: at(100), last_used: null,
  expires_at: at(-200), expires_soon: false, ...extra });

// -- the whole list: cursor walk at limit 100, dedupe by id, short and clipped ------------------------------------
await section('load', async () => {
  const roster = Array.from({ length: 230 }, (_, i) => ({ id: 'agt_' + i }));
  const calls = [];
  const api = { agents: async (params) => {
    calls.push(params);
    const start = Number(params.cursor || 0);
    // the second page repeats one row of the first (an offset cursor after a write moved a row)
    const items = roster.slice(start, start + params.limit).concat(start === 100 ? [roster[3]] : []);
    return { items, total: roster.length, next_cursor: start + params.limit < roster.length ? String(start + params.limit) : null, multiple_owners: true };
  } };
  const all = await bulk.loadAllAgents(api);
  out.load = { count: all.items.length, unique: new Set(all.items.map((a) => a.id)).size, total: all.total, pages: all.pages,
    clipped: all.clipped, short: all.short, limits: calls.map((c) => c.limit), cursors: calls.map((c) => c.cursor), multipleOwners: all.multipleOwners };
  const capped = await bulk.loadAllAgents(api, { maxPages: 2 });
  out.loadCapped = { count: capped.items.length, clipped: capped.clipped, short: capped.short, pages: capped.pages };
  const lossy = { agents: async () => ({ items: [{ id: 'a' }, { id: 'a' }], total: 3, next_cursor: null }) };
  out.loadShort = await bulk.loadAllAgents(lossy).then((r) => ({ count: r.items.length, short: r.short }));
  out.loadAudit = (await bulk.loadAllAgents({ agents: async (p) => { out.auditParam = p.unconfirmed; return { items: [], total: 0, next_cursor: null }; } }, { unconfirmed: true })).items.length;
});

// -- superseded keys ------------------------------------------------------------------------------------------------
await section('superseded', async () => {
  const ids = (list) => list.map((e) => [e.credential.id, e.kind, e.inUse, e.ticked]);
  // (a) an expired, unrevoked key; (b) an older working key of the same scopes, unused; (b) in use (used 3 h ago);
  // the newest working key; a revoked key (never listed).
  const agent = { credentials: [
    key('dead', { working: false, created_at: at(900) }),
    key('old', { created_at: at(500), last_used: at(400) }),
    key('busy', { created_at: at(300), last_used: at(3) }),
    key('new', { created_at: at(10) }),
    key('gone', { revoked: true, working: false, created_at: at(800) }),
  ] };
  out.superseded = ids(bulk.supersededKeys(agent, NOW));
  // codexrev M4: an older working key names the key it keeps (the newest working key of its scopes); a dead one none.
  out.supersededKeep = bulk.supersededKeys(agent, NOW).map((e) => [e.credential.id, e.keep || null]);
  out.newest = bulk.newestWorkingKeys(agent);
  // C1: an older [nudges] carrier key beside a newer work key is not superseded; nor the reverse.
  const carrier = { credentials: [key('nudge', { scopes: ['nudges'], created_at: at(500) }), key('work', { scopes: ['tasks'], created_at: at(10) })] };
  out.carrier = ids(bulk.supersededKeys(carrier, NOW));
  out.carrierNewest = bulk.newestWorkingKeys(carrier).sort();
  // Same scopes in another order are the same set.
  const order = { credentials: [key('x', { scopes: ['tasks', 'read'], created_at: at(500) }), key('y', { scopes: ['read', 'tasks'], created_at: at(10) })] };
  out.order = ids(bulk.supersededKeys(order, NOW));
  // A key with no created_at cannot be called older.
  out.undated = ids(bulk.supersededKeys({ credentials: [key('u', { created_at: null }), key('v', { created_at: at(1) })] }, NOW));
  out.revokeOrder = bulk.revokeOrder(bulk.supersededKeys(agent, NOW)).map((e) => e.credential.id);
});

// -- bulk extend targets ---------------------------------------------------------------------------------------------
await section('targets', async () => {
  const a = { id: 'A', credentials: [key('a1', { expires_soon: true }), key('a2'), key('a3', { working: false, expires_soon: true })] };
  const b = { id: 'B', credentials: [key('b1', { expires_soon: true, revoked: true, working: false })] };
  const pick = (list) => list.map((t) => t.agent.id + ':' + t.credential.id);
  out.targetsSelected = pick(bulk.extendTargets([a, b], 'selected'));
  out.targetsExpiring = pick(bulk.extendTargets([a, b], 'expiring'));
});

// -- the batch runner -------------------------------------------------------------------------------------------------
await section('batch', async () => {
  const fail = (status, message) => Object.assign(new Error(message), { status });
  const entries = ['k1', 'k2', 'k3', 'k4'].map((id) => ({ id }));
  const sent = [];
  const progress = [];
  const extend = await bulk.runBatch(entries, async (e) => { sent.push(e.id); if (e.id === 'k2') throw fail(409, 'Credential is revoked'); return { ok: e.id }; },
    { onProgress: (n, of, e) => progress.push([n, of, e.id]) });
  out.batchProgress = progress;
  out.batchExtend = { sent: [...sent], states: extend.results.map((r) => r.state), done: extend.done, refused: extend.refused, message: extend.results[1].message };
  sent.length = 0;
  const pruned = await bulk.runBatch(entries, async (e) => { sent.push(e.id); if (e.id === 'k3') throw fail(404, 'Unknown credential'); return {}; }, { kind: 'revoke' });
  out.batchPruned = { states: pruned.results.map((r) => r.state), done: pruned.done, gone: pruned.results[2].gone || false };
  sent.length = 0;
  const stop = await bulk.runBatch(entries, async (e) => { sent.push(e.id); if (e.id === 'k2') throw fail(403, 'Not your agent'); return {}; }, { kind: 'revoke' });
  out.batchStopped = { sent: [...sent], states: stop.results.map((r) => r.state), stopped: stop.stopped, notSent: stop.notSent };
  sent.length = 0;
  const notFoundExtend = await bulk.runBatch([{ id: 'k9' }], async () => { throw fail(404, 'Unknown credential'); }, { kind: 'extend' });
  out.batchExtend404 = notFoundExtend.results.map((r) => r.state);
});

// -- sorting ----------------------------------------------------------------------------------------------------------
await section('sort', async () => {
  const ag = (n, extra) => ({ id: n, name: n, display_name: n, credentials: [], ...extra });
  const items = [
    ag('Delta', { credentials: [key('d', { expires_at: at(-10) })] }),
    ag('alpha', { credentials: [key('a', { expires_at: at(-50) })] }),
    ag('Bravo'),
    ag('Charlie', { credentials: [key('c', { expires_at: at(-10) })] }),
  ];
  out.sortDefault = bulk.sortAgents(items).map((a) => a.name);
  out.sortExpiresDesc = bulk.sortAgents(items, 'expires', 'descending').map((a) => a.name);
  out.sortName = bulk.sortAgents(items, 'name').map((a) => a.name);
  out.sortNameDesc = bulk.sortAgents(items, 'name', 'descending').map((a) => a.name);
  out.sortKeys = Object.keys(bulk.SORT_KEYS).sort();
  out.constants = [bulk.LIST_PAGE, bulk.LIST_MAX_PAGES, bulk.IN_USE_HOURS];
});

console.log(JSON.stringify(out));
