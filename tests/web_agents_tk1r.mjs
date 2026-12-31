// Each scenario runs separately so the logic cases have no DOM and every page starts clean.
import assert from 'node:assert/strict';
const [web, scenario, scopes] = process.argv.slice(2);
const bulk = await import(new URL('agentsBulk.js', web));
const now = Date.parse('2028-02-10T12:00:00Z');
Date.now = () => now;
const at = hours => new Date(now + hours * 3600000).toISOString();
const key = (id, extra) => ({ id, working: true, scopes: ['read'], created_at: at(-300),
  last_used: null, expires_soon: true, expires_at: at(48), ...extra });
const agent = (id, credentials, owner = 'mine', ownerName = 'River') => ({
  id, name: id, owner, owner_display_name: ownerName, credentials, enabled: true,
  projects: [], coordinates: [], scopes: ['read'], scopes_source: 'set', attention: 'idle',
});
const later = key('later', { expires_soon: false, expires_at: at(900) });
const fenced = key('fenced', { scopes: ['rooms', 'read'] });
const ended = key('ended', { working: false, expires_at: at(-1), last_used: at(-2) });
const revoked = key('revoked', { working: false, revoked: true, revoked_at: at(-3) });
const held = key('held', { working: false, suspended: { at: at(-3) } });
const invalid = [undefined, null, [], 'read', {}, [null], [1], ['unknown'], ['read', 'unknown'], ['interview'], ['rooms', 'tasks']];
const logic = {
  parity() {
    const server = JSON.parse(scopes);
    assert.deepEqual([...bulk.FENCED_SCOPES].sort(), server.fenced);
    assert.deepEqual([...bulk.ORDINARY_SCOPES].sort(), server.ordinary);
    for (const scope of server.ordinary) assert.equal(bulk.canExtendScope(key('ok', { scopes: [scope] })), true);
    for (const scope of server.fenced) assert.equal(bulk.canExtendScope(key('no', { scopes: ['read', scope] })), false);
  },
  targets() {
    const keys = invalid.map((scopes, i) => key('bad' + i, { scopes }));
    const items = [agent('one', [...keys, key('ok'), later, ended, revoked, held, key('legacy', { working: undefined, expires_soon: undefined })]),
      { ...agent('off', [key('off')]), enabled: false }];
    const ids = mode => bulk.extendTargets(items, mode).map(t => t.credential.id);
    assert.deepEqual(ids('selected'), ['ok', 'later', 'legacy']);
    assert.deepEqual(ids('expiring'), ['ok']);
  },
  counts() {
    const own = agent('Ash', [key('soon'), key('done', { expires_at: at(1) }), later, fenced, revoked, held, ended]);
    const other = agent('Elm', [key('theirs')], 'other');
    const hidden = [agent('Oak', [key('hidden')])];
    const summary = bulk.expiringSummary([own, other], hidden, a => a.owner === 'mine', new Set(['done']));
    assert.deepEqual(summary.targets.map(t => t.credential.id), ['soon']);
    assert.deepEqual(summary.others, [other]);
    assert.equal(summary.hidden, 1);
    assert.equal(summary.blocked, 1);
    assert.equal(summary.first, Date.parse(at(48)));
  },
  activity() {
    for (const [seconds, expected] of [[86399, 'in-use'], [86400, 'idle'], [86401, 'idle'], [0, 'in-use'],
      [-1, 'in-use'], [-300, 'in-use'], [-301, 'unknown']]) {
      const c = key('old', { last_used: now / 1000 - seconds });
      assert.equal(bulk.signInState(c, now), expected);
      const [old] = bulk.supersededKeys(agent('one', [c, key('new', { created_at: at(-1) })]), now);
      assert.equal(old.ticked, expected === 'idle');
    }
    assert.equal(bulk.signInState(key('odd', { last_used: 'unreadable' }), now), 'unknown');
    assert.equal(bulk.signInState(key('never'), now), 'never');
    assert.equal(bulk.signInState(ended, now), 'ended');
    assert.equal(bulk.signInState(revoked, now), 'revoked');
    assert.equal(bulk.signInState(held, now), 'suspended');
  },
};
if (logic[scenario]) { logic[scenario](); process.exit(0); }

const { Element } = await import('./web_dom_shim.mjs');
Element.prototype.showModal = function () { this.open = true; };
Element.prototype.close = function () { this.open = false; };
globalThis.window = { addEventListener() {}, scrollTo() {} };
globalThis.location = { hash: '' };
const { createApi } = await import(new URL('api.js', web));
const view = await import(new URL('views/agents.js', web));
const all = (root, name, value) => root.all(e => e.attributes[name] !== undefined && (value === undefined || e.attributes[name] === value));
const one = (...args) => all(...args)[0];
const action = (p, id) => one(p, 'data-action', id);
const summary = p => one(p, 'data-ending-soon');
const tick = p => p.all(e => e.tagName === 'BUTTON' && e.textContent === 'Tick these agents')[0];
const checked = p => all(p, 'data-select').filter(e => e.checked).map(e => e.attributes['data-select']).sort();
const times = el => el.all(e => e.tagName === 'TIME').map(e => e.attributes.datetime);
const settle = () => new Promise(resolve => setImmediate(resolve));
const calls = [];
async function open(items, { admin = false, extend = false, off = false, wait = false } = {}) {
  let reads = 0;
  const api = createApi(async (method, path) => {
    calls.push([method, path.split('?')[0]]);
    if (path.startsWith('/v1/agents?')) {
      if (++reads > 1 && wait) return new Promise(() => {});
      return { status: 200, data: { items, total: items.length, extend_all_expiring: extend,
        credential_warnings_off: off, multiple_owners: true } };
    }
    return { status: 200, data: { items: [] } };
  });
  const p = await view.list({ api, me: { id: 'mine', superuser: admin }, projects: [],
    query: new URLSearchParams(), setQuery() {}, href: s => '#' + s, currentView: () => 'v' });
  await settle();
  return p;
}
async function search(p, text) {
  const input = one(p, 'data-filter', 'agents');
  input.value = text;
  await input.dispatch('input');
}
async function confirm(p) {
  action(p, 'extend-selected').dispatch('click');
  const dialog = document.body.querySelector('dialog');
  const keys = all(dialog, 'data-confirm-key').map(e => [e.attributes['data-confirm-key'], /ends soon/i.test(e.textContent)]);
  await dialog.all(e => e.tagName === 'BUTTON' && e.textContent === 'Extend')[0].dispatch('click');
  await settle();
  return keys;
}
const page = {
  async summary() {
    const p = await open([agent('Finch', [key('one'), key('two', { expires_at: at(8) }), later]),
      agent('Dove', [key('three')], 'other'), { ...agent('off', [key('off')]), enabled: false }], { admin: true, extend: true });
    assert.match(summary(p).textContent, /3 sign-ins end soon, the first on /);
    assert.deepEqual(times(summary(p)), [at(8)]);
    assert.deepEqual([...summary(p).children].map(e => e.tagName), ['SPAN', 'BUTTON']);   // one flowing text, one button
    assert.equal(action(p, 'extend-all-expiring').textContent, 'Extend all expiring (3)');
    await tick(p).dispatch('click');
    assert.deepEqual(checked(p), ['Dove', 'Finch']);
    await search(p, 'Finch');
    assert.match(summary(p).textContent, /2 sign-ins end soon.*1 more is hidden by the filters\./);
    await tick(p).dispatch('click');
    await search(p, '');
    assert.deepEqual(checked(p), ['Finch']);
    await one(p, 'data-mine-choice', 'Mine').dispatch('click');
    assert.match(summary(p).textContent, /1 more is hidden/);
    await search(p, 'absent');
    assert.ok(!summary(p));
  },
  async quiet() {
    for (const keys of [[], [later, revoked, held, ended], [key('old', { working: undefined, expires_soon: undefined })]]) {
      assert.ok(!summary(await open([agent('Ash', keys)])));
    }
    const p = await open([agent('Ash', [key('zero', { agent_credential_warning_days: 0, expires_soon: false })])], { off: true });
    assert.ok(!summary(p));
    assert.match(summary(await open([agent('Ash', [key('single')])])).textContent, /1 sign-in ends soon/);
  },
  async owners() {
    const name = '<b>Lake</b>';
    const others = [agent('Oak', [key('a'), key('b')], 'u1', name), agent('Elm', [key('c')], 'u2', name)];
    const p = await open([agent('Ash', [key('mine')]), ...others]);
    const line = summary(p);
    assert.match(line.textContent, /1 sign-in ends soon/);
    assert.ok(line.textContent.includes('2 belong to <b>Lake</b> (u1), who can extend them.'));
    assert.ok(line.textContent.includes('1 belongs to <b>Lake</b> (u2), who can extend it.'));
    assert.equal(line.all(e => e.tagName === 'B').length, 0);
    await tick(p).dispatch('click');
    assert.deepEqual(checked(p), ['Ash']);
    const otherOnly = await open(others);
    assert.ok(summary(otherOnly).textContent.includes('belongs to'));
    assert.ok(!tick(otherOnly));
  },
  async tick() {
    const p = await open([agent('Pine', [key('first'), later, fenced, ended]), agent('Beech', [key('far', { expires_soon: false })])]);
    assert.ok(!action(p, 'extend-all-expiring'));
    const before = one(p, 'data-select', 'Beech');
    before.checked = true;
    await before.dispatch('change');
    const count = calls.length;
    await tick(p).dispatch('click');
    assert.equal(calls.length, count);
    assert.deepEqual(checked(p), ['Pine']);
    assert.ok(document.activeElement === action(p, 'extend-selected'));
    assert.deepEqual(await confirm(p), [['first', true], ['later', false]]);
    assert.deepEqual(calls.filter(([method]) => method === 'POST'), ['first', 'later'].map(id => ['POST', '/v1/agents/Pine/credentials/' + id + '/extend']));
  },
  async pending() {
    const p = await open([agent('Pine', [key('sent')]), agent('Elm', [key('next')])], { wait: true, extend: true });
    await search(p, 'Pine');
    await tick(p).dispatch('click');
    await confirm(p);
    assert.ok(!summary(p));
    await search(p, '');
    assert.equal(action(p, 'extend-all-expiring').textContent, 'Extend all expiring (1)');
    assert.match(summary(p).textContent, /1 sign-in ends soon/);
    await tick(p).dispatch('click');
    assert.deepEqual(checked(p), ['Elm']);
  },
  async replace() {
    const p = await open([agent('Pine', [fenced])], { extend: true });
    assert.match(summary(p).textContent, /1 can't be extended; issue a new one\./);
    assert.ok(!tick(p));
    assert.equal(action(p, 'extend-all-expiring').disabled, true);
    await one(p, 'data-open-row', 'Pine').dispatch('click');
    assert.ok(!one(p, 'data-extend'));
    assert.ok(!p.textContent.includes('Extend it under'));
  },
  async status() {
    const keys = [key('busy', { last_used: now / 1000 - 20 }), key('idle', { last_used: at(-25) }),
      key('never'), key('future', { last_used: at(2) }), key('odd', { last_used: 'bad date' }), held, ended,
      key('new', { created_at: at(-1) })];
    const p = await open([agent('Elm', keys)]);
    await one(p, 'data-open-row', 'Elm').dispatch('click');
    for (const [id, label] of Object.entries({ busy: 'In use (last used ', idle: 'Not used since ', never: 'Never used',
      future: 'Last use unknown', odd: 'Last use unknown', held: 'Suspended: an operator confirms it', ended: 'Ended on ' })) {
      for (const attr of ['data-credential', 'data-old-key']) {
        const row = one(p, attr, id);
        assert.ok(row.textContent.trim().startsWith(label), row.textContent);
        assert.ok(!/Invalid Date|NaN|\[object/.test(row.textContent));
      }
    }
    assert.equal(times(one(p, 'data-credential', 'busy'))[0], new Date(now - 20000).toISOString());
  },
  async ended() {
    const p = await open([agent('Elm', [revoked, { ...revoked, id: 'gone', revoked_at: null }, ended])]);
    await one(p, 'data-open-row', 'Elm').dispatch('click');
    const row = id => one(p, 'data-credential', id);
    assert.match(row('revoked').textContent, /^Revoked/);
    assert.deepEqual(times(row('revoked')), [at(-3)]);
    assert.deepEqual(times(row('gone')), []);
    assert.deepEqual(times(row('ended')), [at(-1)]);
    assert.deepEqual(times(one(p, 'data-old-key', 'ended')), [at(-1)]);
    assert.ok(!/in use|expires|last used/i.test(row('ended').textContent));
  },
  async row() {
    const p = await open([agent('Elm', [ended, { ...ended, id: 'older', expires_at: at(-70) }, revoked]),
      agent('Ash', [ended, later]), agent('Oak', [revoked, held])]);
    const cell = id => one(one(p, 'data-agent', id), 'data-label', 'Expires');
    assert.match(cell('Elm').textContent, /^ended /);
    assert.deepEqual(times(cell('Elm')), [at(-1)]);
    assert.deepEqual(times(cell('Ash')), [at(900)]);
    assert.doesNotMatch(cell('Ash').textContent, /ended/);
    assert.equal(cell('Oak').textContent, '—');
  },
};
await page[scenario]();
