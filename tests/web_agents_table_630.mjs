// kittrial-5bb.630: the Agents table under Node (tests/web_dom_shim.mjs) against a stubbed transport that records every
// request with its Idempotency-Key. Bulk extend, revoke old keys, the extend-all setting, search by machine, the
// hidden-by count, the account note, lazy history. argv: shim URL, app.js URL, agents.js URL.
// Prints one JSON object; tests/test_agents_table_630.py asserts on it.
const [shimUrl, appUrl, agentsUrl] = process.argv.slice(2);
const { Element } = await import(shimUrl);
Element.prototype.showModal = function showModal() { this.open = true; };
Element.prototype.close = function close() { this.open = false; return this.dispatch('close'); };
globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
const scrolls = [];
globalThis.window = { isSecureContext: false, addEventListener() {}, scrollY: 0, scrollTo(x, y) { scrolls.push([x, y]); this.scrollY = y; } };
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settle = async () => { for (let i = 0; i < 20; i += 1) await pause(15); };

const NOW = Date.now();
const ago = (hours) => new Date(NOW - hours * 3600 * 1000).toISOString();
const ahead = (hours) => new Date(NOW + hours * 3600 * 1000).toISOString();
const key = (id, extra) => ({ id, revoked: false, working: true, scopes: ['tasks'], created_at: ago(240), last_used: null,
  expires_at: ahead(24 * 20), expires_soon: false, ...extra });
const agent = (id, name, owner, ownerName, credentials, extra = {}) => ({ id, name, display_name: name, owner, owner_display_name: ownerName,
  enabled: true, projects: [], coordinates: [], credentials, scopes: ['tasks'], scopes_source: 'set', machine: null,
  attention: { state: 'idle', counts: { claimable: 0 } }, ...extra });
function roster() {
  return [
    // Heron: k1 newest working (expires soon); k2 older working, same scopes, used 3 h ago (in use); k3 dead.
    agent('agt_heron', 'Heron', 'usr_admin', 'Admin', [
      key('k1', { created_at: ago(24 * 10), expires_soon: true, expires_at: ahead(24 * 3) }),
      key('k2', { created_at: ago(24 * 40), last_used: ago(3) }),
      key('k3', { created_at: ago(24 * 60), working: false, expires_at: ago(24) }),
    ], { machine: 'desk-one' }),
    // Kite: another owner's agent; its key expires soon. Its machine is not shown to anyone but its owner.
    agent('agt_kite', 'Kite', 'usr_cora', 'Cora Lee', [key('c1', { expires_soon: true, expires_at: ahead(24 * 2) })], { machine: 'cora-box' }),
    // Lark: an older [nudges] carrier key beside a newer work key: nothing is superseded.
    agent('agt_lark', 'Lark', 'usr_admin', 'Admin', [key('n1', { scopes: ['nudges'], created_at: ago(24 * 50) }),
      key('w1', { created_at: ago(24 * 5) })]),
  ];
}

let state = { su: true, items: roster(), extendAll: false, fail: {}, fresh: null };
let calls = [];
function transport(method, path, headers, body) {
  const [p] = path.split('?');
  calls.push({ method, path: p, query: path.includes('?') ? path.split('?')[1] : '', key: (headers || {})['Idempotency-Key'] || null,
    body: body === undefined || body === null ? null : (typeof body === 'string' ? JSON.parse(body) : body) });
  const fail = state.fail[method + ' ' + p];
  if (fail) return Promise.resolve({ status: fail.status, data: { error: { code: 'refused', message: fail.message } } });
  let data = { items: [] };
  if (p === '/v1/agents' && method === 'GET') {
    // codexrev M3: an audit (unconfirmed=true) read can be made slow, to answer after a later full read.
    if (state.slowAudit && /unconfirmed=true/.test(path)) {
      const reply = { status: 200, data: { items: state.items.slice(0, 1), total: 1, next_cursor: null, extend_all_expiring: false, multiple_owners: false } };
      return new Promise((resolve) => setTimeout(() => resolve(reply), state.slowAudit));
    }
    data = { items: state.items, total: state.items.length, next_cursor: null, extend_all_expiring: state.extendAll,
      credential_warnings_off: state.warningsOff, multiple_owners: new Set(state.items.map((a) => a.owner)).size > 1 };
  } else if (/^\/v1\/agents\/agt_[a-z]+$/.test(p) && method === 'GET') {
    const id = p.split('/')[3];
    data = (state.fresh && state.fresh[id]) || state.items.find((a) => a.id === id);
  } else if (/\/history$/.test(p)) data = { items: [] };
  else if (/\/extend$/.test(p)) data = { credential: { id: p.split('/')[5], expires_at: '2027-01-01T00:00:00Z' } };
  else if (/\/revoke$/.test(p)) data = { revoked: true };
  return Promise.resolve({ status: 200, data });
}

const { createApi } = await import(new URL('./api.js', appUrl).href);
const view = await import(agentsUrl);
const out = { errors: {} };
async function section(name, fn) { try { await fn(); } catch (error) { out.errors[name] = String(error && error.stack || error).slice(0, 500); } }

const rows = (page) => page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined).map((r) => r.attributes['data-agent']);
const by = (root, attr, value) => root.all((e) => e.attributes[attr] !== undefined && (value === undefined || e.attributes[attr] === value));
const dialogs = () => document.body.all((e) => e.tagName === 'DIALOG');
const button = (root, label) => root.all((e) => e.tagName === 'BUTTON' && e.textContent === label)[0];
async function answer(label) {
  for (let i = 0; i < 200 && !dialogs().length; i += 1) await pause(10);
  const d = dialogs().slice(-1)[0];
  if (!d) return null;
  const text = d.textContent;
  const ok = button(d, label);
  if (ok) await ok.dispatch('click');
  await settle();
  for (const x of dialogs()) { try { await x.close(); } catch (e) { /* closed */ } x.remove(); }
  return text;
}
const posts = () => calls.filter((c) => c.method === 'POST');
async function open({ su = true, items = roster(), extendAll = false, fail = {}, fresh = null, query = '', slowAudit = 0, warningsOff = false } = {}) {
  state = { su, items, extendAll, fail, fresh, slowAudit, warningsOff };
  calls = [];
  for (const d of dialogs()) d.remove();
  const ctx = { api: createApi(transport), href: (p) => '#' + p, go() {}, render() {}, refreshProjects: async () => {},
    me: su ? { id: 'usr_admin', superuser: true, display_name: 'Admin' } : { id: 'usr_alex', superuser: false, display_name: 'Alex' },
    projects: [], query: new URLSearchParams(query), currentView: () => 'v', rememberedProject: () => null,
    setQuery(params) { state.lastQuery = { ...params }; ctx.query = new URLSearchParams(params); } };
  const page = await view.list(ctx);
  await settle();
  return page;
}
const tick = async (page, id) => { const box = by(page, 'data-select', id)[0]; box.checked = true; await box.dispatch('change'); await settle(); };
const openRow = async (page, id) => {
  const b = by(page, 'data-open-row', id)[0];
  if (b.attributes['aria-expanded'] !== 'true') { await b.dispatch('click'); await settle(); }
};
const toggleRow = async (page, id) => { await by(page, 'data-open-row', id)[0].dispatch('click'); await settle(); };

// -- the extend-all setting decides whether "Extend all expiring" is offered -------------------------------------------
await section('setting', async () => {
  const off = await open({ extendAll: false });
  const on = await open({ extendAll: true });
  const unknown = await open({ extendAll: null });
  out.setting = { off: by(off, 'data-action', 'extend-all-expiring').length, on: by(on, 'data-action', 'extend-all-expiring').length,
    unknown: by(unknown, 'data-action', 'extend-all-expiring').length,
    offNotice: by(off, 'data-extend-all-off').length, onNotice: by(on, 'data-extend-all-off').length,
    unknownNotice: by(unknown, 'data-extend-all-off').length,
    onLabel: (by(on, 'data-action', 'extend-all-expiring')[0] || {}).textContent || null, selectedOffered: by(off, 'data-action', 'extend-selected').length };
});

await section('policyNotes', async () => {
  const admin = await open({ items: [], warningsOff: true });
  const member = await open({ su: false, warningsOff: true });
  const warning = by(admin, 'data-credential-warnings-off')[0];
  const extend = by(admin, 'data-extend-all-off')[0];
  const link = (note) => note?.all((element) => element.tagName === 'A')[0]?.attributes.href;
  out.policyNotes = { warningLink: link(warning), extendLink: link(extend),
    memberNotices: by(member, 'data-credential-warnings-off').length + by(member, 'data-extend-all-off').length };
});

// -- extend selected: every working key of the ticked rows, one request each, distinct keys, a refusal does not stop it --
await section('extendSelected', async () => {
  const page = await open({ fail: { 'POST /v1/agents/agt_heron/credentials/k2/extend': { status: 409, message: 'Credential is revoked' } } });
  await tick(page, 'agt_heron'); await tick(page, 'agt_kite');
  const bar = by(page, 'data-action', 'extend-selected')[0];
  const pending = bar.dispatch('click');
  const asked = await answer('Extend');
  await pending; await settle();
  const extends_ = posts().filter((c) => c.path.endsWith('/extend'));
  const report = by(page, 'data-bulk-result')[0];
  out.extendSelected = { asked, paths: extends_.map((c) => c.path.split('/')[5]), keys: extends_.map((c) => c.key),
    report: report ? report.all((e) => e.tagName === 'P')[0].textContent : null,
    states: report ? by(report, 'data-bulk-item').map((li) => [li.attributes['data-bulk-item'], li.attributes['data-bulk-state']]) : null,
    reread: calls.filter((c) => c.method === 'GET' && c.path === '/v1/agents').length };
});

// -- extend all expiring: only the expires_soon working keys of the shown rows ------------------------------------------
await section('extendAll', async () => {
  const items = roster();
  items[0].credentials.push(key('revoked', { revoked: true, expires_soon: true }),
    key('suspended', { suspended: { at: ago(1) }, expires_soon: true }));
  items.push(agent('agt_disabled', 'Disabled', 'usr_admin', 'Admin',
    [key('disabled', { expires_soon: true })], { enabled: false }));
  const page = await open({ extendAll: true, items });
  const pending = by(page, 'data-action', 'extend-all-expiring')[0].dispatch('click');
  const asked = await answer('Extend');
  await pending; await settle();
  out.extendAll = { asked, paths: posts().map((c) => c.path) };
  // Cancel sends nothing.
  const again = await open({ extendAll: true });
  const p2 = by(again, 'data-action', 'extend-all-expiring')[0].dispatch('click');
  await answer('Cancel'); await p2;
  out.extendAllCancel = posts().length;
});

// -- revoke old keys: a fresh read first, the ticked set only, dead keys first, the newest key never ----------------------
await section('revoke', async () => {
  const page = await open();
  await openRow(page, 'agt_heron');
  const block = by(page, 'data-old-keys', 'agt_heron')[0];
  out.oldKeys = block ? by(block, 'data-old-key').map((li) => [li.attributes['data-old-key'], li.attributes['data-old-kind'],
    Boolean(by(li, 'data-old-key-tick')[0] && by(li, 'data-old-key-tick')[0].checked), by(li, 'data-in-use').length > 0]) : null;
  out.oldKeysSummary = block ? block.all((e) => e.tagName === 'SUMMARY')[0].textContent : null;
  // Neon SHOULD-1 (r1 review): each time is a real <time> child, never a stringified element in the text.
  out.oldKeysTimes = block ? by(block, 'data-old-key').map((li) => [li.attributes['data-old-key'],
    li.textContent.includes('[object'), li.all((e) => e.tagName === 'TIME').length]) : null;
  calls = [];
  const pending = by(block, 'data-action', 'revoke-old-keys')[0].dispatch('click');
  const asked = await answer('Revoke');
  await pending; await settle();
  out.revokeDefault = { asked, fresh: calls.filter((c) => c.method === 'GET' && c.path === '/v1/agents/agt_heron').length,
    firstCall: calls[0] ? calls[0].method + ' ' + calls[0].path : null, revoked: posts().map((c) => c.path.split('/')[5]) };
  // Tick the in-use key too: dead first, then the older working key, each with its own idempotency key.
  const page2 = await open();
  await openRow(page2, 'agt_heron');
  const block2 = by(page2, 'data-old-keys', 'agt_heron')[0];
  const inUse = by(block2, 'data-old-key-tick', 'k2')[0]; inUse.checked = true; await inUse.dispatch('change');
  calls = [];
  const p2 = by(block2, 'data-action', 'revoke-old-keys')[0].dispatch('click');
  const asked2 = await answer('Revoke');
  await p2; await settle();
  out.revokeBoth = { asked: asked2, revoked: posts().map((c) => c.path.split('/')[5]), keys: posts().map((c) => c.key),
    bodies: posts().map((c) => c.body) };
  // A 404 on a key of the set is a key already pruned: done.
  const page3 = await open({ fail: { 'POST /v1/agents/agt_heron/credentials/k3/revoke': { status: 404, message: 'Unknown credential' } } });
  await openRow(page3, 'agt_heron');
  const p3 = by(by(page3, 'data-old-keys', 'agt_heron')[0], 'data-action', 'revoke-old-keys')[0].dispatch('click');
  await answer('Revoke'); await p3; await settle();
  const report3 = by(page3, 'data-bulk-result')[0];
  out.revoke404 = report3 ? report3.all((e) => e.tagName === 'P')[0].textContent : null;
  // The fresh read moved on: k1 was revoked elsewhere, so k2 is now the newest working key. Ticked, it is refused.
  const fresh = roster()[0];
  fresh.credentials[0] = { ...fresh.credentials[0], revoked: true, working: false };
  const page4 = await open({ fresh: { agt_heron: fresh } });
  await openRow(page4, 'agt_heron');
  const block4 = by(page4, 'data-old-keys', 'agt_heron')[0];
  const t4 = by(block4, 'data-old-key-tick', 'k2')[0]; t4.checked = true; await t4.dispatch('change');
  calls = [];
  const p4 = by(block4, 'data-action', 'revoke-old-keys')[0].dispatch('click');
  const asked4 = await answer('Revoke');
  await p4; await settle();
  // The set is recomputed from the fresh read: k2 is now the newest working key, so it is not in the set although it
  // was ticked; only the dead key is revoked.
  out.revokeNewestKept = { asked: asked4, revoked: posts().map((c) => c.path.split('/')[5]) };
  // Lark's older [nudges] key is not superseded: no old-keys block.
  const page5 = await open();
  await openRow(page5, 'agt_lark');
  out.larkOldKeys = by(page5, 'data-old-keys', 'agt_lark').length;
});

// -- codexrev M3: only the latest load's answer is shown --------------------------------------------------------------
await section('latestLoad', async () => {
  const page = await open({ slowAudit: 300 });
  const box = page.all((e) => e.attributes['data-filter'] === 'unconfirmed-scopes')[0];
  box.checked = true; box.dispatch('change');           // a slow audit read starts
  await pause(20);
  box.checked = false; box.dispatch('change');          // turned off again: a full read, answered at once
  await pause(600); await settle();                     // the slow audit answer arrives last
  out.latestLoad = { rows: rows(page).sort(), auditNote: by(page, 'data-audit-note').length, busy: page.attributes['aria-busy'] || null };
});

// -- codexrev S2: a batch drops the cached history of every agent it changed ----------------------------------------
await section('historyAfterBatch', async () => {
  const page = await open();
  const historyReads = (aid) => calls.filter((c) => c.path === '/v1/agents/' + aid + '/history').length;
  await openRow(page, 'agt_heron');
  const before = historyReads('agt_heron');
  const block = by(page, 'data-old-keys', 'agt_heron')[0];
  const pending = by(block, 'data-action', 'revoke-old-keys')[0].dispatch('click');
  await answer('Revoke'); await pending; await settle();
  await by(page, 'data-action', 'close-panel')[0].dispatch('click'); await settle();
  await openRow(page, 'agt_heron');
  out.historyAfterBatch = { before, after: historyReads('agt_heron') };
});

// -- codexrev S3: the superuser's confirmation names each owner once, by id, and tells same-named owners apart ------
await section('sameNamedOwners', async () => {
  const items = [
    agent('agt_one', 'One', 'usr_sam_a', 'Sam', [key('o1', { expires_soon: true })]),
    agent('agt_two', 'Two', 'usr_sam_b', 'Sam', [key('t1', { expires_soon: true })]),
    agent('agt_three', 'Three', 'usr_sam_a', 'Sam', [key('h1', { expires_soon: true })]),
  ];
  const page = await open({ items });
  for (const id of ['agt_one', 'agt_two', 'agt_three']) { const tick = by(page, 'data-select', id)[0]; tick.checked = true; await tick.dispatch('change'); }
  const pending = by(page, 'data-action', 'extend-selected')[0].dispatch('click');
  const asked = await answer('Cancel');
  await pending; await settle();
  out.sameNamedOwners = asked;
});

// -- codexrev M2: a refresh never widens the revoke set ---------------------------------------------------------------
await section('noWiden', async () => {
  const rook = () => agent('agt_rook', 'Rook', 'usr_admin', 'Admin', [
    key('r1', { created_at: ago(10) }),
    key('r2', { created_at: ago(400), last_used: Math.floor((NOW - 400 * 3600 * 1000) / 1000) }),
    key('r3', { created_at: ago(500), working: false, expires_at: ago(24) }),
  ]);
  // The fresh read: r2 was just used (epoch seconds, as the service sends it), and a new older working key r4 appeared.
  const fresh = rook();
  fresh.credentials[1] = { ...fresh.credentials[1], last_used: Math.floor(NOW / 1000) };
  fresh.credentials.push(key('r4', { created_at: ago(300) }));
  const page = await open({ items: [rook()], fresh: { agt_rook: fresh } });
  await openRow(page, 'agt_rook');
  const block = by(page, 'data-old-keys', 'agt_rook')[0];
  out.noWidenShown = by(block, 'data-old-key').map((li) => [li.attributes['data-old-key'],
    Boolean(by(li, 'data-old-key-tick')[0] && by(li, 'data-old-key-tick')[0].checked)]);
  calls = [];
  const pending = by(block, 'data-action', 'revoke-old-keys')[0].dispatch('click');
  const asked = await answer('Revoke');
  await pending; await settle();
  out.noWiden = { revoked: posts().map((c) => c.path.split('/')[5]), askedR2: /r2/.test(asked || ''), askedR4: /r4/.test(asked || '') };
});

// -- a member: the account note; a row it does not own offers no tick and no revoke -------------------------------------
await section('member', async () => {
  const mine = agent('agt_wren', 'Wren', 'usr_alex', 'Alex', [key('m1'), key('m0', { working: false, created_at: ago(900) })]);
  const theirs = agent('agt_dove', 'Dove', 'usr_blair', 'Blair', [key('d1'), key('d0', { working: false, created_at: ago(900) })]);
  const page = await open({ su: false, items: [mine, theirs] });
  await openRow(page, 'agt_dove'); await openRow(page, 'agt_wren');
  out.member = { note: (by(page, 'data-account-note')[0] || {}).textContent || null,
    ticks: by(page, 'data-select').map((e) => e.attributes['data-select']),
    revokeButtons: by(page, 'data-action', 'revoke-old-keys').length,
    oldKeyTicks: by(page, 'data-old-key-tick').map((e) => e.attributes['data-old-key-tick']) };
  const su = await open();
  out.superuserNote = by(su, 'data-account-note').length;
});

// -- search: name, owner, and machine only where the row shows it ----------------------------------------------------------
await section('search', async () => {
  const page = await open();
  const input = page.all((e) => e.attributes['data-filter'] === 'agents')[0];
  const find = async (text) => { input.value = text; await input.dispatch('input'); await settle(); return rows(page).sort(); };
  out.search = { own: await find('desk-one'), others: await find('cora-box'), owner: await find('Cora'), none: await find('') };
});

// -- the count line names what hides rows, with a one-click clear ---------------------------------------------------------
await section('hidden', async () => {
  const page = await open({ query: 'owner=mine' });
  const top = by(page, 'data-agent-pages', 'top')[0];
  out.hidden = { count: (by(top, 'data-agent-count')[0] || {}).textContent || null, reasons: by(top, 'data-hidden-by').map((e) => e.textContent.trim()),
    bottom: by(page, 'data-agent-pages', 'bottom').length, rows: rows(page).sort() };
  await by(top, 'data-action', 'clear-narrowing')[0].dispatch('click'); await settle();
  out.hiddenCleared = { rows: rows(page).sort(), count: (by(by(page, 'data-agent-pages', 'top')[0], 'data-agent-count')[0] || {}).textContent || null };
});

// -- J2: details open in one side panel; the table is not rebuilt, no row grows; history read once and kept ------------
await section('lazy', async () => {
  const plain = (id, name) => agent(id, name, 'usr_admin', 'Admin', [key(id + '-k')]);
  const page = await open({ items: [plain('agt_rook', 'Rook'), plain('agt_tern', 'Tern'), roster()[0]] });
  const historyReads = () => calls.filter((c) => /\/history$/.test(c.path)).length;
  const panels = () => by(page, 'data-agent-panel').map((e) => e.attributes['data-agent-panel']);
  const table = () => page.all((e) => e.tagName === 'TABLE')[0];
  const trs = () => table().all((e) => e.tagName === 'TR').length;
  const expanded = (id) => by(page, 'data-open-row', id)[0].attributes['aria-expanded'];
  const table0 = table(); const trs0 = trs();
  out.lazy = { panelsAtLoad: panels(), historyAtLoad: historyReads(), marked: by(page, 'data-needs-attention').map((e) => e.attributes['data-needs-attention']),
    detailsRows: by(page, 'data-agent-details-row').length };
  window.scrollY = 640;
  await openRow(page, 'agt_rook');
  const active = document.activeElement;
  out.lazy.afterOpen = { panels: panels(), history: historyReads(), expanded: expanded('agt_rook'), sameTable: table() === table0, rowsAdded: trs() - trs0,
    focus: active && active.attributes ? active.attributes['data-action'] || null : null,
    machineKeys: by(page, 'data-panel-machine-keys', 'agt_rook').map((e) => e.textContent) };
  // Another agent replaces it in the one panel.
  await openRow(page, 'agt_heron');
  out.lazy.another = { panels: panels(), history: historyReads(), rookExpanded: expanded('agt_rook'), heronExpanded: expanded('agt_heron'), sameTable: table() === table0 };
  // Esc closes: the scroll and the focus go back.
  window.scrollY = 9999;
  const aside = page.all((e) => e.attributes['data-agent-panel'] === 'agt_heron')[0];
  for (const handler of aside.listeners.keydown || []) await handler({ type: 'keydown', key: 'Escape', target: aside, preventDefault() {} });
  await settle();
  out.lazy.afterEsc = { panels: panels(), scroll: scrolls.slice(-1)[0] || null, expanded: expanded('agt_heron'),
    focus: document.activeElement && document.activeElement.attributes ? document.activeElement.attributes['data-open-row'] || null : null, sameTable: table() === table0 };
  // Reopen: history kept, not read again; the Close button closes too.
  await openRow(page, 'agt_rook');
  out.lazy.afterReopen = { panels: panels(), history: historyReads() };
  await by(page, 'data-action', 'close-panel')[0].dispatch('click'); await settle();
  out.lazy.afterClose = { panels: panels(), rows: trs() - trs0 };
  out.nulls = page.all((e) => e._childNodes.some((c) => !(c.tagName) && c.data === 'null')).length;
});

// -- J3: find an agent without scrolling: Runs in (the tool field), Status (attention, plus Disabled), with Project,
// Owner, Online and the search, all in the browser over the whole loaded list --------------------------------------
await section('find', async () => {
  const four = () => [
    agent('agt_heron', 'Heron', 'usr_admin', 'Admin', [key('h1')], { tool: 'VS Code', attention: { state: 'blocked', counts: {} }, projects: ['alpha'] }),
    agent('agt_kite', 'Kite', 'usr_admin', 'Admin', [key('k1')], { tool: 'Claude Code', attention: { state: 'changes-requested', counts: {} }, projects: ['beta'] }),
    agent('agt_lark', 'Lark', 'usr_admin', 'Admin', [key('l1')], { enabled: false, projects: ['alpha'] }),
    agent('agt_wren', 'Wren', 'usr_admin', 'Admin', [key('w1')], { tool: 'VS Code', attention: { state: 'working', counts: {} } }),
  ];
  const control = (page, k) => page.all((e) => e.tagName === 'SELECT' && e.attributes['data-agent-filter'] === k)[0] || null;
  const options = (page, k) => { const c = control(page, k); return c ? c.all((e) => e.tagName === 'OPTION').map((o) => o.textContent) : null; };
  async function choose(page, k, v) { const c = control(page, k); c.value = v; await c.dispatch('change'); await settle(); }
  const agentReads = () => calls.filter((c) => c.method === 'GET' && c.path === '/v1/agents').length;
  const page = await open({ items: four() });
  out.find = { kinds: options(page, 'kind'), statuses: options(page, 'status'),
    kiteChip: (by(page, 'data-agent', 'agt_kite')[0].all((e) => e.tagName === 'TD' && (e.className || e.attributes.class) === 'col-state')[0] || { textContent: null }).textContent };
  await choose(page, 'kind', 'VS Code');
  out.find.kind = { rows: rows(page).sort(), query: state.lastQuery,
    reasons: by(page, 'data-hidden-by').map((e) => e.attributes['data-hidden-by']).filter((v, i, a) => a.indexOf(v) === i) };
  await choose(page, 'status', 'blocked');
  out.find.both = { rows: rows(page).sort(), query: state.lastQuery };
  await choose(page, 'kind', 'all');
  await choose(page, 'status', 'feedback');
  out.find.feedback = rows(page).sort();
  await choose(page, 'status', 'disabled');
  out.find.disabled = rows(page).sort();
  const showAll = by(page, 'data-action', 'show-all')[0];
  if (showAll) { await showAll.dispatch('click'); await settle(); }
  out.find.cleared = { rows: rows(page).sort(), query: state.lastQuery };
  out.find.reads = agentReads();
  const again = await open({ items: four(), query: 'kind=VS+Code&status=blocked' });
  out.find.reload = rows(again).sort();
  out.find.noneMatch = (await open({ items: four(), query: 'kind=Nothing' }).then((pg) => rows(pg).length));
});

console.log(JSON.stringify(out));
