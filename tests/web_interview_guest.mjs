import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';

const [shim, appFile, scenario] = process.argv.slice(2);
await import(shim);
if (!globalThis.crypto) globalThis.crypto = webcrypto;
const { start } = await import(appFile);

const secret = 'A'.repeat(43);
const csrf = 'B'.repeat(43);
const link = 'il-000000000001';
const sessionHash = '#/interview/session/' + link;
const endpoint = '/v1/interview/' + link + '/';
const draftKey = 'orchestra-interview-draft:' + link;
const requests = [];
const storage = () => ({
  entries: new Map(),
  getItem(key) { return this.entries.get(key) ?? null; },
  setItem(key, value) { this.entries.set(key, String(value)); },
  removeItem(key) { this.entries.delete(key); },
});
globalThis.sessionStorage = storage();
globalThis.localStorage = storage();
globalThis.location = { origin: 'https://interviews.test', hash: '' };
globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
globalThis.window = { addEventListener() {}, scrollTo() {}, localStorage, sessionStorage };

let bound = false;
let closed = null;
let miss = false;
let uncertain = false;
let question = true;
let nonce = null;
let count = 0;
const messages = [];
const publicStatus = () => ({ link, state: 'bound', csrf, label: 'Morning desk', intro: '<b>Hand over</b>',
  open_question: question ? { text: 'What should change?' } : null, messages });

async function transport(method, path, headers, encoded) {
  const body = encoded && JSON.parse(encoded);
  requests.push({ method, path, headers, body });
  assert.ok(path.startsWith('/v1/interview/'), `Unexpected guest request ${path}`);
  assert.ok(!path.includes('?') && !path.includes(secret));
  assert.ok(!Object.keys(headers).some((key) => key.toLowerCase() === 'authorization'));
  assert.ok(!location.hash.includes(secret));
  if (path === '/v1/interview/view') {
    assert.deepEqual(body, { token: secret });
    if (miss) return { status: 404, data: { error: { code: 'link_not_found', message: 'Link not found' } } };
    return { status: 200, data: { link, state: bound ? 'bound' : 'pending', check_code_needed: !bound } };
  }
  if (path === '/v1/interview/bind') {
    assert.equal(body.token, secret);
    assert.equal(body.code, '481516');
    assert.match(body.nonce, /^[A-Za-z0-9_-]{22}$/);
    if (nonce) assert.equal(body.nonce, nonce);
    nonce = body.nonce;
    if (uncertain) { uncertain = false; return { status: 0, data: null }; }
    assert.equal(bound, false);
    bound = true;
    return { status: 200, data: publicStatus() };
  }
  if (path === endpoint + 'me') {
    assert.ok(!headers['X-CSRF-Token']);
    if (closed) return { status: closed === 'interview_links_disabled' ? 403 : 410,
      data: { error: { code: closed, message: 'The interview is closed.' } } };
    assert.ok(bound);
    return { status: 200, data: publicStatus() };
  }
  assert.equal(headers['X-CSRF-Token'], csrf);
  assert.match(body.operation_id, /^[A-Za-z0-9_-]{8,128}$/);
  if (path === endpoint + 'answer') {
    count += 1;
    question = false;
    const line = { kind: 'answer', text: body.text, author: { name: 'Morning desk' }, sequence: count };
    messages.push(line);
    return { status: 200, data: { line, paused: false } };
  }
  if (path === endpoint + 'forget') {
    closed = 'guest_session_refused';
    return { status: 200, data: { forgotten: true } };
  }
  throw new Error('Unexpected request ' + path);
}

async function boot(hash) {
  location.hash = hash;
  const root = document.createElement('div');
  await start(root, { transport });
  return root;
}

async function type(root, text) {
  const answer = root.querySelector('textarea');
  assert.ok(answer, root.textContent);
  answer.value = text;
  await answer.dispatch('input');
  assert.deepEqual([...sessionStorage.entries], [[draftKey, text]]);
  assert.deepEqual([...localStorage.entries], []);
}

if (scenario === 'member-not-ready') {
  const { list } = await import(new URL('./views/interviews.js', appFile));
  const ctx = {
    projects: [{ id: 'north', archived: false }],
    href: (value) => '#' + value,
    api: {
      interviews: async () => ({
        enabled: true, off_sentence: null, bind_ready: false,
        not_ready_sentence: 'Interview links are not ready on this installation: the operator starts the service with its public origin (--public-origin) first.',
        may_invite: true, check_code_default: true, default_ttl_hours: 72, min_ttl_hours: 1, max_ttl_hours: 168,
        items: [],
      }),
    },
  };
  const page = await list(ctx, { pid: 'north' });
  assert.match(page.textContent, /--public-origin/);
  process.exit(0);
}

if (scenario === 'member-finished-binding') {
  const { detail } = await import(new URL('./views/interviews.js', appFile));
  const actions = [];
  const source = { enabled: true, may_invite: true, lines: [], last_sequence: 0,
    interview: { state: 'closed', label: 'Morning desk', intro: 'Hand over',
      links: [{ id: link, state: 'finished', inviter: 'usr_inviter', binding_confirmed_at: null }] } };
  const ctx = { me: { id: 'usr_inviter' }, projects: [{ id: 'north' }], href: (value) => '#' + value,
    api: { interview: async () => source, interviewAction: async (...args) => {
      actions.push(args);
      source.interview.links[0].binding_confirmed_at = new Date().toISOString();
      return { link: source.interview.links[0] };
    } } };
  const memberPage = await detail(ctx, { pid: 'north', iid: 'iv-000000000002' });
  const confirm = () => memberPage.all((item) => item.tagName === 'BUTTON' && item.textContent === 'That was them')[0];
  assert.ok(confirm(), memberPage.textContent);
  await confirm().dispatch('click');
  assert.deepEqual(actions, [['north', 'iv-000000000002', 'confirm-binding', { link_id: link }]]);
  assert.equal(confirm(), undefined);
  process.exit(0);
}

if (scenario === 'unknown') {
  miss = true;
  const root = await boot('#/interview/' + secret);
  assert.deepEqual(requests.map((item) => item.path), ['/v1/interview/view']);
  assert.match(root.textContent, /Link not found/);
  process.exit(0);
}

uncertain = true;
let root = await boot('#/interview/' + secret);
assert.equal(location.hash, sessionHash);
assert.deepEqual(requests.map((item) => item.path), ['/v1/interview/view']);
assert.ok(!root.textContent.includes('Hand over'));
const startForm = root.querySelector('form');
startForm.querySelector('input').value = '481516';
await startForm.dispatch('submit');
assert.deepEqual(requests.map((item) => item.path), ['/v1/interview/view', '/v1/interview/bind']);
assert.equal(bound, false);
const retryForm = root.querySelector('form');
retryForm.querySelector('input').value = '481516';
await retryForm.dispatch('submit');
assert.equal(bound, true);
assert.ok(root.textContent.includes('<b>Hand over</b>'));
assert.equal(root.querySelector('b'), null);
assert.deepEqual([...sessionStorage.entries], []);

async function send(text) {
  await type(root, text);
  await root.querySelector('form').dispatch('submit');
  assert.deepEqual([...sessionStorage.entries], []);
  assert.deepEqual([...localStorage.entries], []);
}

if (scenario === 'resume') {
  await send('<em>First</em>');
  assert.equal(root.querySelector('em'), null);
  question = true;
  root = await boot(sessionHash);
  await send('Second');
  question = true;
  root = await boot('#/interview/' + secret);
  await send('Third');
  assert.equal(count, 3);
  assert.equal(requests.filter((item) => item.path === '/v1/interview/bind').length, 2);
} else if (scenario === 'forget') {
  await type(root, 'A private draft');
  await root.all((node) => node.getAttribute('data-action') === 'interview-forget')[0].dispatch('click');
  assert.equal(closed, 'guest_session_refused');
  assert.deepEqual([...sessionStorage.entries], []);
  assert.deepEqual([...localStorage.entries], []);
} else {
  await type(root, 'A private draft');
  closed = scenario;
  root = await boot(sessionHash);
  assert.equal(root.querySelector('textarea'), null);
  assert.deepEqual([...sessionStorage.entries], []);
  assert.deepEqual([...localStorage.entries], []);
}
