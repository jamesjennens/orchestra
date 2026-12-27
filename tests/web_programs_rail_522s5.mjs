// kittrial-5bb.522 slice 5a: "Programs" in the rail and the /programs page
// (docs/design/PROJECT_CROSS_SECTION_DESIGN.md §3.4, §7 item 5). Boots web/js/app.js under Node with
// tests/web_dom_shim.mjs over a stubbed transport that records every request.
//
// argv: [script], shim URL, app.js URL. Prints one JSON object of observations;
// tests/test_programs_rail_522s5.py asserts on it. The page is observed only through the DOM and the request log,
// so at a base without the slice every observation is present and only its value is wrong.
const [shimUrl, appUrl] = process.argv.slice(2);
await import(shimUrl);

globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
let listeners = {};
globalThis.window = {
  isSecureContext: false,
  addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
  scrollTo() {},
};
const app = await import(appUrl);
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

class Storage {
  constructor() { this.map = new Map(); }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { this.map.set(k, String(v)); }
  removeItem(k) { this.map.delete(k); }
}

const project = (id, extra = {}) => ({ id, name: id[0].toUpperCase() + id.slice(1), role: 'contributor', usable: true,
  archived: false, program: false, members: ['usr_cora'], created_at: '2026-10-01T00:00:00Z', ...extra });
const PLAIN = project('plain');
const PROG = project('prog', { program: true });
const SECOND = project('second', { program: true, role: 'viewer' });
const THIRD = project('third', { program: true, role: 'owner' });

const PROGRAM_READ = { coverage: { text: '' }, areas: { items: [] }, interfaces: { state: 'not-available', note: '' },
  requirements: { items: [], scope: '' }, decisions: { items: [], scope: '' }, suggestions: { items: [] } };
const WORK = { assigned: [], to_review: [], agents: [], agent_prompts: [], waiting_on_you: null };

const hasClass = (e, name) => String(e.className || '').split(/\s+/).includes(name);

// One page: `ctl.projects` is what GET /v1/projects answers now; `ctl.fail` makes that read answer 503.
async function boot({ projects, hash = '#/', su = false }) {
  const calls = [];
  const ctl = { projects, fail: false };
  async function transport(method, path) {
    calls.push(method + ' ' + path);
    const p = path.split('?')[0];
    if (p === '/v1/sessions/current') return { status: 200, data: { csrf_token: 'tok',
      user: { id: 'usr_cora', username: 'cora', display_name: 'Cora Lee', superuser: su } } };
    if (p === '/v1/projects') return ctl.fail ? { status: 503, data: { error: 'busy', message: 'busy' } }
      : { status: 200, data: { items: ctl.projects } };
    if (p === '/v1/me/work') return { status: 200, data: WORK };
    if (/^\/v1\/projects\/[^/]+\/program$/.test(p)) return { status: 200, data: PROGRAM_READ };
    return { status: 200, data: { items: [], total: 0, next_cursor: null } };
  }
  listeners = {};
  const root = document.createElement('div');
  location.hash = hash;
  await app.start(root, { transport, storage: new Storage() });
  await settle();
  const go = async (to) => {
    location.hash = to;
    for (const fn of listeners.hashchange || []) await fn();
    await settle();
  };
  return { root, calls, ctl, go };
}

function rail(root) {
  const sections = root.all((e) => hasClass(e, 'rail-section'));
  const links = (s) => s.all((e) => e.tagName === 'A' && hasClass(e, 'nav-link'));
  const label = (a) => (a.children[0] ? a.children[0].textContent : '');
  const view = (a) => ({ href: a.attributes.href, count: a.children[1] ? a.children[1].textContent : null,
    current: a.attributes['aria-current'] || null });
  const all = sections.flatMap(links);
  return {
    entries: all.filter((a) => label(a) === 'Programs').map(view),
    current: all.filter((a) => a.attributes['aria-current']).map((a) => [label(a), a.attributes.href]),
    // What each section starts with, so an empty or misplaced section shows.
    sections: sections.map((s) => (links(s)[0] ? label(links(s)[0]) : s.textContent ? 'text:' + s.textContent.slice(0, 20) : 'empty')),
  };
}
function page(root) {
  const main = root.querySelector('#main');
  const one = (test) => (main.all(test)[0] || { textContent: null }).textContent;
  return {
    title: one((e) => e.tagName === 'H1'),
    lede: one((e) => hasClass(e, 'lede')),
    text: main.textContent,
    cards: main.all((e) => hasClass(e, 'card')).map((c) => ({ href: c.attributes.href || null,
      name: c.all((e) => e.tagName === 'H2')[0]?.textContent || null,
      role: c.all((e) => hasClass(e, 'role'))[0]?.textContent || null })),
    alerts: main.all((e) => e.attributes.role === 'alert').map((e) => e.textContent),
    empties: main.all((e) => e.attributes['data-state'] === 'empty').map((e) => e.textContent),
    buttons: main.all((e) => e.tagName === 'BUTTON').map((e) => e.textContent),
  };
}
const look = (h) => ({ rail: rail(h.root), page: page(h.root), hash: location.hash });

const out = { errors: {} };
async function section(name, fn) {
  try { out[name] = await fn(); } catch (error) { out.errors[name] = String((error && error.stack) || error).slice(0, 600); }
}

// `projects` first on My work, then on /programs.
async function both(projects, extra = {}) {
  const h = await boot({ projects, ...extra });
  const home = look(h);
  await h.go('#/programs');
  return { home, list: look(h) };
}

await section('none', () => both([PLAIN]));
await section('one', () => both([PLAIN, PROG]));
await section('three', () => both([PLAIN, PROG, SECOND, THIRD]));
await section('threeSuperuser', () => both([PLAIN, PROG, SECOND, THIRD], { su: true }));
await section('archived', () => both([PLAIN, PROG, SECOND, project('old', { program: true, archived: true })]));
await section('unusable', () => both([PLAIN, PROG, SECOND, project('broken', { program: true, usable: false })]));
await section('loose', () => both([PLAIN, PROG, SECOND, project('words', { program: 'yes' }), project('number', { program: 1 })]));
await section('onProgram', async () => {
  const h = await boot({ projects: [PLAIN, PROG], hash: '#/p/prog/program' });
  return look(h);
});
await section('roles', async () => {
  const seen = {};
  for (const role of ['viewer', 'contributor', 'coordinator', 'owner', 'superuser']) {
    const su = role === 'superuser';
    const h = await boot({ projects: [PLAIN, { ...PROG, role }], su });
    seen[role] = rail(h.root).entries;
  }
  return seen;
});
await section('homeCalls', async () => {
  const without = await boot({ projects: [PLAIN] });
  const withOne = await boot({ projects: [PLAIN, PROG] });
  const withThree = await boot({ projects: [PLAIN, PROG, SECOND, THIRD] });
  return { without: without.calls, one: withOne.calls, three: withThree.calls };
});
await section('listCalls', async () => {
  const h = await boot({ projects: [PLAIN, PROG, SECOND, THIRD] });
  h.calls.length = 0;
  await h.go('#/programs');
  return { title: page(h.root).title, calls: h.calls.slice() };
});
// The client half of the access matrix for this slice's rail part: each role, the same steps, the whole log.
await section('matrix', async () => {
  const seen = {};
  for (const role of ['viewer', 'contributor', 'coordinator', 'owner', 'superuser']) {
    const h = await boot({ projects: [PLAIN, { ...PROG, role }, { ...SECOND, role }], su: role === 'superuser' });
    const step = async (to) => { h.calls.length = 0; await h.go(to); return h.calls.slice(); };
    const home = h.calls.slice();
    seen[role] = { home, list: await step('#/programs'), listed: page(h.root).cards.map((c) => c.href),
      open: await step('#/p/prog/program') };
  }
  return seen;
});
// A failed re-read on /programs, then Try again once the server answers.
await section('failed', async () => {
  const h = await boot({ projects: [PLAIN, PROG, SECOND] });
  h.ctl.fail = true;
  await h.go('#/programs');
  const during = look(h);
  h.ctl.fail = false;
  const retry = h.root.querySelector('#main').all((e) => e.tagName === 'BUTTON' && e.textContent === 'Try again')[0];
  h.calls.length = 0;
  if (retry) { await retry.dispatch('click'); await settle(); }
  return { during, after: look(h), retryCalls: h.calls.slice() };
});
// Try again, and then another page before the list answers: that page is not drawn again.
await section('lateRetry', async () => {
  const h = await boot({ projects: [PLAIN, PROG, SECOND] });
  h.ctl.fail = true;
  await h.go('#/programs');
  const retry = h.root.querySelector('#main').all((e) => e.tagName === 'BUTTON' && e.textContent === 'Try again')[0];
  h.ctl.fail = false;
  const answered = retry ? retry.dispatch('click') : null;
  location.hash = '#/account';
  for (const fn of listeners.hashchange || []) fn();
  const shown = h.root.querySelector('#main');
  await answered; await settle();
  return { had: Boolean(retry), same: h.root.querySelector('#main') === shown };
});
// A program accepted after the page was opened: /programs reads the list again.
await section('fresh', async () => {
  const h = await boot({ projects: [PLAIN, PROG] });
  h.ctl.projects = [PLAIN, PROG, SECOND];
  await h.go('#/programs');
  return look(h);
});

console.log(JSON.stringify(out));
