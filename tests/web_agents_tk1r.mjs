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
  expiryOrder() {
    const rows = [
      { ...agent('Ancient', [{ ...ended, expires_at: at(-4000) }]), enabled: false },
      agent('Yesterday', [{ ...ended, expires_at: at(-24) }, { ...ended, expires_at: at(-5000) }]),
      agent('Tonight', [key('soon', { expires_at: at(8) }), later]),
      agent('Month', [key('month', { expires_at: at(720) })]),
      agent('Gone', [revoked]), agent('Held', [held, ended]), agent('Undated', [key('live', { expires_at: null }), ended]),
    ];
    const order = direction => bulk.sortAgents(rows, 'expires', direction).map(a => a.name);
    const tail = ['Yesterday', 'Ancient', 'Gone', 'Held', 'Undated'];
    assert.deepEqual(order('ascending'), ['Tonight', 'Month', ...tail]);
    assert.deepEqual(order('descending'), ['Month', 'Tonight', ...tail]);
  },
  uncertain() {
    const older = key('old', { last_used: 'unreadable' });
    const fresh = bulk.supersededKeys(agent('Elm', [older, key('new', { created_at: at(-1) })]));
    assert.equal(fresh.length, 1);
    const sent = (uncertain, explicit) => bulk.revokeSelection(fresh,
      new Map([['old', { checked: true, uncertain, explicit }]])).length;
    assert.equal(sent(false, false), 0);
    assert.equal(sent(false, true), 0);
    assert.equal(sent(true, false), 0);
    assert.equal(sent(true, true), 1);
  },
  suspended() {
    for (const working of [true, false, undefined]) {
      const fresh = bulk.supersededKeys(agent('Elm', [{ ...held, working }]));
      assert.equal(fresh[0].ticked, false);
      const sent = (state, explicit) => bulk.revokeSelection(fresh,
        new Map([['held', { checked: true, state, explicit }]])).length;
      assert.equal(sent('ended', false), 0);
      assert.equal(sent('unknown', true), 0);
      assert.equal(sent('suspended', false), 0);
      assert.equal(sent('suspended', true), 1);
    }
  },
  overflow() {
    for (const n of [-1e15, 1e15]) assert.equal(bulk.momentOf(n), null);
  },
  badScopes() {
    assert.deepEqual(bulk.newestWorkingKeys(agent('Elm', [key('bad', { scopes: {} }), key('ordinary')])), ['bad', 'ordinary']);
  },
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
    const hidden = [agent('Oak', [key('hidden')]), agent('Fir', [key('other')], 'other')];
    const summary = bulk.expiringSummary([own, other], hidden, a => a.owner === 'mine', new Set(['done']));
    assert.deepEqual(summary.targets.map(t => t.credential.id), ['soon']);
    assert.deepEqual(summary.others.map(t => t.agent), [other]);
    assert.deepEqual(summary.others.map(t => t.credential.id), ['theirs']);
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
async function open(items, { admin = false, extend = false, off = false, wait = false, reply = () => null } = {}) {
  let reads = 0;
  const api = createApi(async (method, path) => {
    calls.push([method, path.split('?')[0]]);
    const custom = reply(method, path.split('?')[0], reads);
    if (path.startsWith('/v1/agents?')) reads++;
    if (custom) return custom;
    if (path.startsWith('/v1/agents?')) {
      if (reads > 1 && wait) return new Promise(() => {});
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
async function confirm(p, inspect = () => {}) {
  action(p, 'extend-selected').dispatch('click');
  const dialog = document.body.querySelector('dialog');
  inspect(dialog);
  const keys = all(dialog, 'data-confirm-key').map(e => [e.attributes['data-confirm-key'], /ends soon/i.test(e.textContent)]);
  await dialog.all(e => e.tagName === 'BUTTON' && e.textContent === 'Extend')[0].dispatch('click');
  await settle();
  return keys;
}
const five = () => Array.from({ length: 5 }, (_, i) => agent('Pine' + i, [key('k' + i)]));
const button = (root, label) => root.all(e => e.tagName === 'BUTTON' && e.textContent === label)[0];
const result = p => one(p, 'data-bulk-result');
const cell = (p, id) => one(one(p, 'data-agent', id), 'data-label', 'Expires');
const failedRead = (method, path, reads) => path === '/v1/agents' && reads === 1 ? { status: 503 } : null;
function readError(p, counts) {
  const error = one(p, 'data-state', 'error');
  assert.ok(result(p) && error);
  assert.ok(result(p).textContent.includes(counts), result(p).textContent);
  assert.ok(p.textContent.indexOf(counts) < p.textContent.indexOf(error.textContent));
  assert.doesNotMatch(p.textContent, /Nothing was changed/);
  assert.match(error.textContent, /The list could not be read again\./);
  assert.ok(!summary(p));
}
async function single(reply, wait = false) {
  const p = await open([agent('Pine', [key('mine')])], { reply, wait, extend: true });
  await one(p, 'data-open-row', 'Pine').dispatch('click');
  const sent = one(p, 'data-extend', 'mine').dispatch('click');
  await button(document.body.querySelector('dialog'), 'Extend existing credential').dispatch('click');
  await sent;
  await settle();
  assert.equal(calls.filter(([method]) => method === 'POST').length, 1);
  return p;
}
const posts = () => calls.filter(([method]) => method === 'POST').length;
const dialogClick = async label => {
  const dialog = document.body.querySelector('dialog');
  assert.ok(dialog && button(dialog, label), label);
  await button(dialog, label).dispatch('click');
  await settle();
};
async function choose(p, id) {
  const box = one(p, 'data-select', id);
  box.checked = true;
  await box.dispatch('change');
}
async function batch(p) {
  await tick(p).dispatch('click');
  await confirm(p);
}
async function panelClick(control, label) {
  if (control.disabled) return; // The shim would deliver a click even to a disabled button.
  control.dispatch('click');
  await dialogClick(label);
}
const oldAgent = agent('Pine', [ended, later]);
const freshPine = (_, path) => path === '/v1/agents/Pine' ? { status: 200, data: oldAgent } : null;
const extension = 'Extend existing credential';
const hint = /None of the ticked agents/;
const urgent = (id, hours = 9) => key(id, { expiry_warning: 'urgent', expires_at: at(hours) });
const blockedSoon = { ...urgent('locked'), scopes: fenced.scopes };
const running = 'Nothing was sent: another change is still running. Try again when its report is here.';
const toasts = () => document.body.all(e => /^toast( |$)/.test(e.className || '')).map(e => e.textContent);
const sentTo = () => calls.filter(([method]) => method === 'POST').map(([, path]) => path);
const dialogs = () => document.body.all(e => e.tagName === 'DIALOG');
const answerIn = async (dialog, label) => { await button(dialog, label).dispatch('click'); await settle(); await settle(); };
// Every POST waits until free() is called.
function heldPosts() {
  const waiting = [];
  return { reply: m => m === 'POST' ? new Promise(resolve => waiting.push(resolve)) : null,
    free: async (answer = { status: 200, data: {} }) => { for (const done of waiting.splice(0)) done(answer); for (let i = 0; i < 5; i++) await settle(); } };
}
const page = {
  async revokeDuringBatch() {
    const slow = heldPosts();
    const p = await open([agent('Ash', [key('leaked')]), agent('Elm', [key('slow')])], { reply: slow.reply });
    await one(p, 'data-open-row', 'Ash').dispatch('click');
    await choose(p, 'Elm');
    // The dialog is open before the batch begins, so the grey button can't keep this one away.
    button(p, 'Revoke').dispatch('click');
    const [revocation] = dialogs();
    action(p, 'extend-selected').dispatch('click');
    await answerIn(dialogs().find(d => d !== revocation), 'Extend');
    assert.deepEqual(sentTo(), ['/v1/agents/Elm/credentials/slow/extend']);
    assert.deepEqual(toasts(), []);
    await answerIn(revocation, 'Revoke');
    assert.deepEqual(toasts(), [running]);
    assert.equal(posts(), 1);
    await slow.free();
    assert.match(result(p).textContent, /1 extended, 0 refused/);
    assert.equal(posts(), 1);
    // Afterwards the same revocation goes out.
    await panelClick(button(p, 'Revoke'), 'Revoke');
    assert.equal(sentTo()[1], '/v1/agents/Ash/credentials/leaked/revoke');
  },
  async oldKeysDuringBatch() {
    const slow = heldPosts();
    let found;
    const p = await open([oldAgent, agent('Elm', [key('slow')])], { reply: (m, path) => path === '/v1/agents/Pine'
      ? new Promise(resolve => { found = () => resolve({ status: 200, data: oldAgent }); }) : slow.reply(m) });
    await one(p, 'data-open-row', 'Pine').dispatch('click');
    action(p, 'revoke-old-keys').dispatch('click');
    await settle();
    await choose(p, 'Elm');
    await confirm(p);
    found();
    await settle();
    await dialogClick('Revoke');
    assert.deepEqual(toasts(), [running]);
    assert.ok(!one(p, 'data-bulk-progress', 'revoke'));
    assert.equal(posts(), 1);
    await slow.free();
    assert.match(result(p).textContent, /1 extended, 0 refused/);
    assert.equal(posts(), 1);
  },
  async selectedDuringChange() {
    const slow = heldPosts();
    const p = await open([agent('Ash', [key('one')]), agent('Elm', [key('two')])], { reply: slow.reply });
    await one(p, 'data-open-row', 'Ash').dispatch('click');
    await choose(p, 'Elm');
    action(p, 'extend-selected').dispatch('click');
    const [extending] = dialogs();
    button(p, 'Revoke').dispatch('click');
    await answerIn(dialogs().find(d => d !== extending), 'Revoke');
    await answerIn(extending, 'Extend');
    assert.deepEqual(toasts(), [running]);
    assert.ok(!one(p, 'data-bulk-progress'));
    assert.deepEqual(sentTo(), ['/v1/agents/Ash/credentials/one/revoke']);
    await slow.free();
    assert.match(result(p).textContent, /1 revoked, 0 refused/);
    assert.deepEqual(checked(p), ['Elm']);
  },
  async justExtendedSpeaks() {
    // The list isn't read again yet, so the page still knows the key as just extended.
    const p = await open([agent('Ash', [key('one')])], { wait: true });
    await one(p, 'data-open-row', 'Ash').dispatch('click');
    await choose(p, 'Ash');
    action(p, 'extend-selected').dispatch('click');
    const [bulkOne] = dialogs();
    one(p, 'data-extend', 'one').dispatch('click');
    const single = dialogs().find(d => d !== bulkOne);
    one(p, 'data-extend', 'one').dispatch('click');
    const second = dialogs().find(d => d !== bulkOne && d !== single);
    await answerIn(single, extension);
    assert.ok(result(p));
    const said = 'Nothing was sent: this sign-in was just extended.';
    await answerIn(bulkOne, 'Extend');
    assert.deepEqual(toasts(), [said]);
    await answerIn(second, extension);
    assert.deepEqual(toasts(), [said, said]);
    assert.ok(!one(p, 'data-bulk-progress'));
    assert.equal(posts(), 1);
    // It can still be revoked.
    await panelClick(button(p, 'Revoke'), 'Revoke');
    assert.equal(sentTo()[1], '/v1/agents/Ash/credentials/one/revoke');
    assert.deepEqual(toasts(), [said, said]);
  },
  async revokeFocus() {
    // Two sign-ins with one label: after a fresh list the focus stays on the one it was on.
    const roster = () => [agent('Ash', [key('one', { label: 'web: new secret' }), key('two', { label: 'web: new secret' })]),
      agent('Elm', [key('slow')])];
    for (const id of ['one', 'two']) {
      let answer;
      const p = await open(roster(), { reply: (_, path, n) => path === '/v1/agents' && n === 1
        ? new Promise(resolve => { answer = () => resolve({ status: 200, data: { items: roster(), total: 2, multiple_owners: true } }); }) : null });
      await choose(p, 'Elm');
      await confirm(p);
      await one(p, 'data-open-row', 'Ash').dispatch('click');
      const before = one(p, 'data-revoke', id);
      before.focus();
      answer();
      for (let i = 0; i < 5; i++) await settle();
      const after = one(p, 'data-revoke', id);
      assert.ok(after !== before, 'the panel was not built again');
      assert.equal(document.activeElement.getAttribute('data-revoke'), id);
      assert.ok(after === document.activeElement);
    }
  },
  async greyRevoke() {
    for (const [answer, read] of [[{ status: 200, data: {} }, null], [{ status: 409 }, null], [{ status: 503 }, null],
      [{ status: 0 }, null], [{ status: 200, data: {} }, 503]]) {
      const slow = heldPosts();
      const p = await open([agent('Ash', [key('one'), later]), agent('Elm', [key('slow')])],
        { reply: (m, path, n) => read && path === '/v1/agents' && n === 1 ? { status: read } : slow.reply(m) });
      await one(p, 'data-open-row', 'Ash').dispatch('click');
      const grey = () => all(p, 'data-revoke').map(b => Boolean(b.disabled));
      assert.deepEqual(grey(), [false, false]);
      await choose(p, 'Elm');
      await confirm(p);
      assert.deepEqual(grey(), [true, true]);
      assert.ok(all(p, 'data-revoke').every(b => b.textContent === 'Revoke'));
      await slow.free(answer);
      assert.ok(result(p));
      if (read) {
        await button(p, 'Try again').dispatch('click');
        await settle();
        if (!one(p, 'data-agent-panel')) await one(p, 'data-open-row', 'Ash').dispatch('click');
      }
      assert.deepEqual(grey(), [false, false], JSON.stringify([answer, read]));
    }
  },
  async greyOldKeys() {
    const slow = heldPosts();
    const p = await open([oldAgent, agent('Elm', [key('slow')])], { reply: slow.reply });
    await one(p, 'data-open-row', 'Pine').dispatch('click');
    await choose(p, 'Elm');
    await confirm(p);
    assert.equal(action(p, 'revoke-old-keys').disabled, true);
    await slow.free();
    assert.equal(action(p, 'revoke-old-keys').disabled, false);
  },
  async ownWords() {
    const { fetchTransport } = await import(new URL('api.js', web));
    const { describeRead } = await import(new URL('ui.js', web));
    for (const name of ['TypeError', 'AbortError']) {
      globalThis.fetch = async () => { throw Object.assign(new Error('gone'), { name }); };
      const lost = await fetchTransport('POST', '/', {}, null);
      assert.equal(lost.status, 0);
      assert.ok(lost.data.error.message);
      for (const kind of ['extend', 'revoke']) {
        const p = await open([agent('Ash', [key('one')])], { reply: (m, path, n) => m === 'POST' || (path === '/v1/agents' && n === 1) ? lost : null });
        if (kind === 'extend') await batch(p);
        else {
          await one(p, 'data-open-row').dispatch('click');
          await panelClick(button(p, 'Revoke'), 'Revoke');
        }
        await settle();
        assert.equal(one(p, 'data-bulk-item', 'one').textContent, 'Ash · one: no answer; it may have worked, look again');
        assert.match(one(p, 'data-state', 'error').textContent, /could not be reached\. The list could not be read again\./);
        assert.doesNotMatch(p.textContent, /The server said/);
      }
      for (const after of [true, false]) assert.doesNotMatch(describeRead({ ...lost.data.error, status: 0 }, after), /The server said/);
    }
  },
  async justExtended() {
    const p = await open([agent('Ash', [key('one')])], { wait: true });
    await batch(p);
    await choose(p, 'Ash');
    assert.ok(action(p, 'extend-selected').disabled);
    assert.doesNotMatch(one(p, 'data-bulk').textContent, hint);
  },
  async busyHint() {
    const p = await open([agent('Ash', [fenced]), agent('Elm', [key('one')])],
      { extend: true, reply: m => m === 'POST' ? new Promise(() => {}) : null });
    await choose(p, 'Ash');
    assert.match(p.textContent, hint);
    action(p, 'extend-all-expiring').dispatch('click');
    await dialogClick('Extend');
    assert.equal(posts(), 1);
    assert.doesNotMatch(p.textContent, hint);
  },
  async outcomes() {
    const answers = [
      { status: 502 },
      { status: 503, data: { error: { code: 'busy', message: '  Check again later.  ' } } },
      { status: 501 }, { status: 409 }, { status: 500, data: { error: { code: 'offline' } } },
    ];
    for (const kind of ['extend', 'revoke']) {
      const a = agent('Ash', answers.map((_, i) => kind === 'extend' ? key('k' + i) : { ...ended, id: 'k' + i }));
      const p = await open([a], { reply: (m, path) => m === 'POST' ? answers[Number(path.split('/')[5].slice(1))]
        : path === '/v1/agents/Ash' ? { status: 200, data: a } : null });
      if (kind === 'extend') await batch(p);
      else {
        await one(p, 'data-open-row').dispatch('click');
        action(p, 'revoke-old-keys').dispatch('click');
        await settle();
        await dialogClick('Revoke');
      }
      const item = i => one(p, 'data-bulk-item', 'k' + i);
      assert.deepEqual(answers.map((_, i) => item(i).getAttribute('data-bulk-state')),
        ['unanswered', 'unanswered', 'refused', 'refused', 'unanswered']);
      assert.match(result(p).textContent, /2 refused, 3 no answer/);
      for (const i of [0, 1, 4]) {
        const said = i === 1 ? ' The server said: Check again later.' : '';
        assert.equal(item(i).textContent, 'Ash · k' + i + ': no answer (' + answers[i].status + '); it may have worked, look again' + said);
      }
    }
  },
  async revokeOffline() {
    const p = await open([oldAgent], { reply: (m, path) => m === 'POST' ? { status: 0 } : freshPine(m, path) });
    await one(p, 'data-open-row').dispatch('click');
    action(p, 'revoke-old-keys').dispatch('click');
    await settle();
    await dialogClick('Revoke');
    assert.match(result(p).textContent, /0 revoked, 0 refused, 1 no answer/);
    assert.equal(one(p, 'data-bulk-item', 'ended').textContent, 'Pine · ended: no answer; it may have worked, look again');
  },
  async changeRead() {
    const p = await open(five(), { admin: true, reply: (_, path, n) => path === '/v1/agents' && n === 2 ? { status: 503 } : null });
    await batch(p);
    assert.ok(result(p));
    const box = one(p, 'data-filter', 'unconfirmed-scopes');
    box.checked = true;
    await box.dispatch('change');
    await settle();
    assert.ok(!result(p));
    assert.match(one(p, 'data-state', 'error').textContent, /Nothing was changed/);
    assert.doesNotMatch(p.textContent, /could not be read again/);
  },
  async nextBatch() {
    let visible;
    const p = await open([agent('Elm', [key('one')])], { reply: m => {
      if (m === 'POST' && posts() === 2) visible = Boolean(result(p));
    } });
    await batch(p);
    assert.ok(result(p));
    await batch(p);
    assert.equal(visible, false);
    assert.ok(result(p));
  },
  async lostRead() {
    const p = await open(five(), { reply: (_, path, n) => path === '/v1/agents' && n === 1 ? { status: 0 } : null });
    await batch(p);
    readError(p, '5 extended');
  },
  async retryTwice() {
    const p = await open(five(), { reply: (_, path, n) => path === '/v1/agents' && (n === 1 || n === 2) ? { status: 503 } : null });
    await batch(p);
    const report = result(p);
    for (let i = 0; i < 2; i++) {
      readError(p, '5 extended');
      const retry = button(p, 'Try again');
      retry.focus();
      await retry.dispatch('click');
      assert.ok(result(p) === report);
      assert.ok(document.activeElement === (i ? report : button(p, 'Try again')));
    }
    assert.ok(!button(p, 'Try again'));
    assert.equal(posts(), 5);
  },
  async retrySearch() {
    for (const move of [false, true]) {
      let resume;
      const p = await open([], { admin: true, reply: (_, path, n) => path !== '/v1/agents' ? null
        : n === 0 ? { status: 503 } : new Promise(resolve => { resume = resolve; }) });
      const retry = button(p, 'Try again');
      retry.focus();
      const pending = retry.dispatch('click');
      const audit = one(p, 'data-filter', 'unconfirmed-scopes');
      if (move) audit.focus();
      resume({ status: 200, data: { items: [], total: 0 } });
      await pending;
      assert.ok(document.activeElement === (move ? audit : one(p, 'data-filter', 'agents')));
    }
  },
  async panelOutcomes() {
    for (const label of [extension, 'Revoke']) {
      const p = await open([agent('Ash', [key('one')])], { reply: m => m === 'POST' ? { status: 503 } : null });
      await one(p, 'data-open-row').dispatch('click');
      await panelClick(button(p, label), label);
      assert.ok(result(p));
      assert.match(result(p).textContent, /0 refused, 1 no answer/);
      assert.equal(one(p, 'data-bulk-item', 'one').textContent, 'Ash · one: no answer (503); it may have worked, look again');
    }
  },
  async singleRevoke() {
    const p = await open([agent('Ash', [key('one')])], { reply: failedRead });
    await one(p, 'data-open-row').dispatch('click');
    await panelClick(button(p, 'Revoke'), 'Revoke');
    readError(p, '1 revoked, 0 refused');
    assert.equal(posts(), 1);
  },
  async urgentGroups() {
    for (const plural of [false, true]) {
      const p = await open([agent('Elm', [key('mine')]), agent('Fir', [urgent('theirs')], 'u', 'Lake'),
        agent('Ash', plural ? [fenced, blockedSoon] : [blockedSoon]),
        agent('Oak', [key('hill')], 'v', 'Hill'), ...(plural ? [agent('Bay', [key('two')], 'u', 'Lake')] : [])]);
      const text = summary(p).textContent;
      assert.ok(text.includes(plural ? '2 belong to Lake, the first ends in 9 hours; ask them to extend them.'
        : '1 belongs to Lake and ends in 9 hours; ask them to extend it.'), text);
      assert.ok(text.includes(plural ? "2 sign-ins of Ash can't be extended, the first ends in 9 hours. Whoever"
        : "1 sign-in of Ash can't be extended and ends in 9 hours. Whoever"), text);
      assert.match(text, /1 belongs to Hill; ask them to extend it\./);
    }
  },
  async blockedTone() {
    assert.match(summary(await open([agent('Ash', [blockedSoon])])).className, /\bcrit\b/);
  },
  async mixedCard() {
    for (const [keys, phrase] of [
      [[fenced, key('one')], 'The other one can be extended under What it may do.'],
      [[key('one'), fenced, key('two')], 'The others can be extended under What it may do.'],
      [[key('one')], 'Extend it under What it may do'],
    ]) {
      const p = await open([agent('Ash', keys)]);
      await one(p, 'data-open-row').dispatch('click');
      const text = one(p, 'data-agent-panel').textContent;
      assert.ok(text.includes(phrase), phrase);
      assert.doesNotMatch(text, /\.  Extend/);
    }
  },
  async panelBusy() {
    let finish;
    const p = await open([agent('Ash', [key('one')])], { wait: true,
      reply: m => m === 'POST' ? new Promise(resolve => { finish = resolve; }) : null });
    await one(p, 'data-open-row').dispatch('click');
    const extend = () => one(p, 'data-extend');
    await panelClick(extend(), extension);
    await panelClick(extend(), extension);
    assert.equal(posts(), 1);
    assert.ok(extend().disabled);
    finish({ status: 200, data: {} });
    await settle();
    assert.ok(result(p));
    await panelClick(extend(), extension);
    assert.equal(posts(), 1);
    assert.ok(extend().disabled);
  },
  async panelDuringBatch() {
    const p = await open([agent('Ash', [key('one')])], { reply: m => m === 'POST' ? new Promise(() => {}) : null });
    await one(p, 'data-open-row').dispatch('click');
    await batch(p);
    await panelClick(one(p, 'data-extend'), extension);
    assert.equal(posts(), 1);
    assert.ok(one(p, 'data-extend').disabled);
  },
  async revokeBusy() {
    let finish;
    const p = await open([oldAgent], { wait: true, reply: (_, path) => path === '/v1/agents/Pine'
      ? new Promise(resolve => { finish = () => resolve({ status: 200, data: oldAgent }); }) : null });
    await one(p, 'data-open-row').dispatch('click');
    const revoke = action(p, 'revoke-old-keys');
    const click = () => { if (!revoke.disabled) revoke.dispatch('click'); };
    click();
    click();
    assert.equal(calls.filter(([, path]) => path === '/v1/agents/Pine').length, 1);
    finish();
    await settle();
    assert.ok(revoke.disabled);
    await dialogClick('Cancel');
    assert.ok(!revoke.disabled);
    click();
    finish();
    await settle();
    await dialogClick('Revoke');
    assert.equal(posts(), 1);
    assert.match(result(p).textContent, /1 revoked/);
    assert.ok(!one(p, 'data-bulk-progress', 'revoke'));
  },
  async singleDate() {
    const p = await single(m => m === 'POST' ? { status: 200, data: { credential: { expires_at: at(900) } } } : null);
    assert.deepEqual(times(result(p)), [at(900)]);
  },
  async singleHistory() {
    const p = await single();
    await action(p, 'close-panel').dispatch('click');
    await one(p, 'data-open-row').dispatch('click');
    assert.equal(calls.filter(([, path]) => path === '/v1/agents/Pine/history').length, 2);
  },
  async dueNow() {
    const p = await open([{ ...agent('Ash', [key('one', { expires_at: at(-0.1) })]), last_seen_at: at(-1) },
      agent('Bay', [key('two'), key('three')], null, null)]);
    assert.match(summary(p).textContent, /1 sign-in is due now \(.+\)\./);
    assert.match(summary(p).textContent, /2 belong to somebody else; ask their owners to extend them\./);
    assert.equal(one(p, 'data-label', 'Last seen').getAttribute('title'), null);
  },
  async filterFocus() {
    const p = await open([agent('Ash', [key('one')]), agent('Bay', [key('two')], 'other')], { admin: true });
    const online = one(p, 'data-agent-filter', 'online');
    online.focus();
    online.value = 'quiet';
    await online.dispatch('change');
    assert.ok(document.activeElement === one(p, 'data-agent-filter', 'online'));
    const mine = one(p, 'data-mine-choice', 'Mine');
    mine.focus();
    await mine.dispatch('click');
    assert.ok(document.activeElement === one(p, 'data-mine-choice', 'Mine'));
  },
  async sameName() {
    const p = await open([agent('Ash', [key('a')], null, 'Lake'), agent('Bay', [key('b')], 'u', 'Lake')]);
    assert.match(summary(p).textContent, /1 belongs to Lake; ask them/);
    assert.match(summary(p).textContent, /1 belongs to Lake \(u\); ask them/);
  },
  async retry() {
    const p = await open(five(), { reply: failedRead });
    await tick(p).dispatch('click');
    await confirm(p);
    readError(p, '5 extended, 0 refused');
    assert.ok(document.activeElement === result(p));
    await button(p, 'Try again').dispatch('click');
    assert.ok(!one(p, 'data-state', 'error'));
    assert.equal(all(p, 'data-select').length, 5);
    assert.match(result(p).textContent, /5 extended/);
    assert.equal(calls.filter(([, path]) => path === '/v1/agents').length, 3);
    assert.equal(calls.filter(([method]) => method === 'POST').length, 5);
  },
  async session() {
    let posts = 0;
    const p = await open(five(), { reply: (method, path, reads) =>
      (method === 'POST' && ++posts === 3) || (reads && path === '/v1/agents') ? { status: 401 } : null });
    await tick(p).dispatch('click');
    await confirm(p);
    assert.equal(posts, 3);
    readError(p, '2 extended, 1 refused, 2 not sent');
    assert.match(p.textContent, /session has ended/);
  },
  async singleFailure() {
    readError(await single(failedRead), '1 extended');
  },
  async singlePending() {
    const p = await single(undefined, true);
    assert.ok(!summary(p));
    assert.equal(action(p, 'extend-all-expiring').textContent, 'Extend all expiring (0)');
  },
  async unmanaged() {
    const other = agent('Elm', [fenced], 'other');
    assert.ok(!summary(await open([other])));
    const p = await open([other, agent('Oak', [{ ...fenced, id: 'a' }, { ...fenced, id: 'b' }])]);
    assert.match(summary(p).textContent, /2 sign-ins of Oak can't be extended/);
    assert.doesNotMatch(summary(p).textContent, /Elm|issue a new/i);
  },
  async advice() {
    for (const a of [agent('Elm', [key('one')], 'other'), { ...agent('Elm', [key('two')]), enabled: false }]) {
      const p = await open([a]);
      await one(p, 'data-open-row').dispatch('click');
      assert.match(one(p, 'data-agent-panel').textContent, /A credential expires/);
      assert.doesNotMatch(p.textContent, /Extend it under/);
    }
  },
  async revokeWarnings() {
    const a = agent('Pine', [held, key('odd', { last_used: 'bad' }), key('new', { created_at: at(-1) })]);
    const p = await open([a], { reply: (_, path) => path === '/v1/agents/Pine' ? { status: 200, data: a } : null });
    assert.equal(cell(await open([agent('Still', [held, ended])]), 'Still').textContent, '—');
    await one(p, 'data-open-row').dispatch('click');
    for (const id of ['held', 'odd']) {
      const box = one(p, 'data-old-key-tick', id);
      assert.ok(!box.checked);
      box.checked = true;
      await box.dispatch('change');
    }
    action(p, 'revoke-old-keys').dispatch('click');
    await settle();
    const dialog = document.body.querySelector('dialog');
    assert.match(one(dialog, 'data-confirm-key', 'held').textContent, /suspended; an operator can still confirm it/);
    assert.match(one(dialog, 'data-confirm-key', 'odd').textContent, /last use unknown/);
    await button(dialog, 'Revoke').dispatch('click');
    await settle();
    assert.ok(result(p) && document.activeElement === result(p));
  },
  async urgency() {
    const p = await open([agent('Elm', [key('one', { expires_at: at(20) }), key('two', { expiry_warning: 'urgent' })])]);
    assert.match(summary(p).className, /\bcrit\b/);
    const other = agent('Oak', [key('third', { expiry_warning: 'urgent' })], 'other');
    assert.match(summary(await open([other])).className, /\bcrit\b/);
    const filtered = await open([other, agent('Elm', [key('fourth')])]);
    await search(filtered, 'Elm');
    assert.match(summary(filtered).className, /\bwarn\b/);
    assert.match(summary(p).textContent, /the first in 20 hours \(.+\)\./);
    assert.match(summary(await open([agent('Elm', [key('one')])])).className, /\bwarn\b/);
  },
  async dates() {
    const date = '2028-02-11T08:09:47.000Z';
    const after = '2028-05-11T08:09:47.000Z';
    const p = await open([agent('Elm', [key('one', { expires_at: date }), ended, revoked])],
      { reply: method => method === 'POST' ? { status: 200, data: { credential: { expires_at: after } } } : null });
    const check = (root, iso) => {
      const t = one(root, 'datetime', iso);
      assert.ok(t, root.textContent);
      const label = new Date(iso).toLocaleString(undefined, { year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit' });
      assert.ok(t.textContent.includes(label), t.textContent);
      assert.ok(!root.textContent.includes(iso));
    };
    check(summary(p), date);
    // The column of a sign-in that still works says how long, as before: it is the narrow one on a phone.
    assert.equal(one(cell(p, 'Elm'), 'datetime', date).textContent, new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' }).format(20, 'hour'));
    await one(p, 'data-open-row').dispatch('click');
    check(one(p, 'data-credential', 'ended'), at(-1));
    check(one(p, 'data-credential', 'revoked'), at(-3));
    check(one(p, 'data-credential', 'one'), date);
    await tick(p).dispatch('click');
    await confirm(p, dialog => check(dialog, date));
    check(result(p), after);
  },
  async skew() {
    const p = await open([agent('Elm', [key('busy', { last_used: now / 1000 + 300 }), key('new', { created_at: at(-1) })])]);
    await one(p, 'data-open-row').dispatch('click');
    for (const [attr, tone] of [['data-credential', 'ok'], ['data-old-key', 'warn']]) {
      const chip = one(one(p, attr, 'busy'), 'data-in-use');
      assert.ok(chip.className.split(' ').includes(tone));
      assert.equal(chip.textContent, 'In use (last used just now)');
      assert.deepEqual(times(chip), [new Date(now + 300000).toISOString()]);
    }
  },
  async unanswered() {
    let posts = 0;
    const p = await open(five(), { reply: method => method === 'POST' && ++posts === 3 ? { status: 0 } : null });
    await tick(p).dispatch('click');
    await confirm(p);
    assert.equal(posts, 5);
    assert.match(result(p).textContent, /4 extended, 0 refused, 1 no answer/);
    assert.match(one(p, 'data-bulk-item', 'k2').textContent, /no answer; it may have worked, look again/);
  },
  async focus() {
    const statuses = new Set();
    const set = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function (name, value) {
      if (name === 'role' && value === 'status') statuses.add(this);
      set.call(this, name, value);
    };
    let resume;
    const p = await open(five(), { extend: true, reply: (method, path) =>
      method === 'POST' && path.includes('/k1/') ? new Promise(resolve => { resume = resolve; }) : null });
    const line = summary(p);
    const words = line.firstChild;
    const before = statuses.size;
    const originalTick = tick(p);
    const focused = node => assert.ok(node && node === document.activeElement);
    const input = one(p, 'data-filter');
    input.focus();
    for (const q of ['P', 'Pi', 'Pin', 'Pine']) {
      await search(p, q);
      focused(input);
    }
    const box = one(p, 'data-select', 'Pine0');
    box.focus();
    box.checked = true;
    await box.dispatch('change');
    focused(one(p, 'data-select', 'Pine0'));
    const sort = one(p, 'data-sort', 'name');
    sort.focus();
    await sort.dispatch('click');
    focused(one(p, 'data-sort', 'name'));
    tick(p).focus();
    await tick(p).dispatch('click');
    focused(action(p, 'extend-selected'));
    assert.equal(statuses.size, before);
    assert.ok(summary(p) === line && line.firstChild === words && tick(p) === originalTick);
    await confirm(p);
    assert.ok(summary(p) === line);
    focused(one(p, 'data-bulk-progress'));
    assert.equal(tick(p).disabled, true);
    assert.match(summary(p).textContent, /4 sign-ins end soon/);
    assert.equal(action(p, 'extend-all-expiring').textContent, 'Extend all expiring (4)');
    resume({ status: 200, data: {} });
    await settle();
    focused(result(p));
    assert.equal(result(p).getAttribute('tabindex'), '-1');
    assert.equal(statuses.size, before + 2); // progress and report
    assert.equal([...statuses].filter(e => e.getAttribute('data-ending-soon') !== null).length, 1);
    assert.ok(summary(p) === line);
    await search(p, 'no match');
    assert.ok(!summary(p));
    await search(p, '');
    assert.ok(summary(p) === line);
  },
  async missingOwners() {
    const rows = [agent('Elm', [key('a')], null, 'Lake'), agent('Pine', [key('b')], null, 'Hill')];
    const line = summary(await open(rows));
    for (const name of ['Lake', 'Hill']) assert.ok(line.textContent.includes('1 belongs to ' + name + '; ask them to extend it.'));
    const p = await open(rows, { admin: true });
    await tick(p).dispatch('click');
    await confirm(p, dialog => assert.equal(one(dialog, 'data-confirm-owners').textContent, 'Owners: Lake, Hill'));
  },
  async hidden() {
    const p = await open([agent('Elm', [key('a'), key('b')]), agent('Pine', [fenced]),
      agent('Pike', [key('c')]), agent('Ash', [key('d')], 'other')]);
    await search(p, 'Pi');
    assert.match(summary(p).textContent, /2 more are hidden by the filters\./);
    await search(p, 'Pine');
    assert.match(summary(p).textContent, /3 that you can extend are hidden by the filters\./);
  },
  async disabled() {
    const p = await open([agent('Elm', [fenced])]);
    const box = one(p, 'data-select');
    box.checked = true;
    await box.dispatch('change');
    assert.equal(action(p, 'extend-selected').disabled, true);
    assert.match(one(p, 'data-bulk').textContent, /None of the ticked agents' sign-ins can be extended\./);
  },
  async futureEnd() {
    const p = await open([agent('Elm', [{ ...ended, expires_at: at(3) }])]);
    assert.equal(cell(p, 'Elm').textContent, '—');
    await one(p, 'data-open-row').dispatch('click');
    const row = one(p, 'data-credential', 'ended');
    assert.match(row.textContent, /^Ended /);
    assert.deepEqual(times(row), []);
  },

  async summary() {
    const p = await open([agent('Finch', [key('one'), key('two', { expires_at: at(8) }), later]),
      agent('Dove', [key('three')], 'other'), { ...agent('off', [key('off')]), enabled: false }], { admin: true, extend: true });
    assert.match(summary(p).textContent, /3 sign-ins end soon, the first in 8 hours /);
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
    assert.match(summary(await open([agent('Ash', [key('single')])])).textContent, /1 sign-in ends in 2 days \(.+\)\./);
  },
  async owners() {
    const name = '<b>Lake</b>';
    const others = [agent('Oak', [key('a'), key('b')], 'u1', name), agent('Elm', [key('c')], 'u2', name)];
    const p = await open([agent('Ash', [key('mine')]), ...others]);
    const line = summary(p);
    assert.match(line.textContent, /1 sign-in ends in 2 days \(.+\)\./);
    assert.ok(line.textContent.includes('2 belong to <b>Lake</b> (u1); ask them to extend them.'));
    assert.ok(line.textContent.includes('1 belongs to <b>Lake</b> (u2); ask them to extend it.'));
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
    assert.match(summary(p).textContent, /1 sign-in ends in 2 days \(.+\)\./);
    await tick(p).dispatch('click');
    assert.deepEqual(checked(p), ['Elm']);
  },
  async replace() {
    const p = await open([agent('Pine', [fenced])], { extend: true });
    const advice = "1 sign-in of Pine can't be extended. Whoever set Pine up has to give it a new one.";
    assert.ok(summary(p).textContent.includes(advice));
    assert.ok(!tick(p));
    assert.equal(action(p, 'extend-all-expiring').disabled, true);
    await one(p, 'data-open-row', 'Pine').dispatch('click');
    assert.ok(one(p, 'data-agent-panel').textContent.includes(advice));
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
process.exit(0); // a message on the page would keep its timer, and this process, for seconds
