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
let summary = null;
const confirmed = [];
const messages = [];
const publicStatus = () => ({ link, state: 'bound', csrf, label: 'Morning desk', intro: '<b>Hand over</b>',
  open_question: question ? { text: 'What should change?' } : null, messages,
  progress: summary ? '2 of 2 covered' : '0 of 2 covered', summary });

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
  if (path === endpoint + 'correct') {
    count += 1;
    const line = { kind: 'correction', text: body.text, author: { name: 'Morning desk' }, sequence: count };
    messages.push(line);
    return { status: 200, data: { line, paused: false, replayed: false } };
  }
  if (path === endpoint + 'confirm') {
    confirmed.push(body);
    closed = 'interview_closed';
    return { status: 200, data: { link, state: 'finished', summary_sequence: body.summary_sequence,
      transcript: 'Interview: Morning desk\n\nSummary: <i>One list</i>\n' } };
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

if (scenario === 'member-items') {
  // Step 3c (kittrial-5bb.673): the items part of the member's page, design 2.5 step 6.
  const { detail } = await import(new URL('./views/interviews.js', appFile));
  const notice = "Drafted by an automated assistant from a guest's answers. Read the whole text before accepting: it becomes a project record that agents act on.";
  const markup = '<img src=x onerror=alert(1)>';
  const long = 'Full text ' + 'A'.repeat(1200) + ' END_MARKER';
  const actions = [];
  const source = { enabled: true, may_invite: true, lines: [], last_sequence: 6, preparing: true,
    preparing_message: 'The confirmed items are being prepared', items: null, notice: null, confirmed_summary: null,
    interview: { state: 'closed', label: 'Morning desk', intro: 'Hand over',
      links: [{ id: link, state: 'finished', inviter: 'usr_inviter', binding_confirmed_at: '2026-12-16T10:00:00Z' }] } };
  const ctx = { me: { id: 'usr_inviter' }, projects: [{ id: 'north' }], href: (value) => '#' + value,
    api: { interview: async () => source, interviewAction: async (...args) => { actions.push(args); return {}; } } };
  let memberPage = await detail(ctx, { pid: 'north', iid: 'iv-000000000002' });
  assert.match(memberPage.textContent, /The confirmed items are being prepared/);
  Object.assign(source, { preparing: false, preparing_message: null, notice,
    confirmed_summary: { sequence: 3, text: 'Summary ' + markup },
    items: [{ sequence: 4, item_kind: 'requirement', title: markup, text: long, state: 'proposed',
      provenance: 'answered by guest Morning desk, invited by Cora' },
    { sequence: 5, item_kind: 'question', title: 'Which desk?', text: 'Which desk owns it?', state: 'proposed',
      provenance: 'answered by guest Morning desk, invited by Cora' }] });
  memberPage = await detail(ctx, { pid: 'north', iid: 'iv-000000000002' });
  assert.ok(memberPage.textContent.includes(notice));
  assert.ok(memberPage.textContent.includes('Summary ' + markup));
  assert.ok(memberPage.textContent.includes(long));
  assert.ok(memberPage.textContent.includes(markup));
  assert.equal(memberPage.querySelector('img'), null);
  const accept = memberPage.all((node) => node.getAttribute('data-action') === 'item-accept');
  assert.equal(accept.length, 1);
  await accept[0].dispatch('click');
  assert.deepEqual(actions, [['north', 'iv-000000000002', 'items/4/accept', {}]]);
  assert.equal(memberPage.all((node) => node.getAttribute('data-action') === 'item-answer').length, 1);
  process.exit(0);
}

if (scenario === 'member-lines') {
  // kittrial-5bb.673 r2 (agy F2): a confirmed interview's read with eight kinds of stored line (no
  // skip, pause, decision or intent line). The service's item lines and the completion marker (no
  // author) are not messages; the note is shown by its points.
  const { detail } = await import(new URL('./views/interviews.js', appFile));
  const cora = { id: 'usr_00000000000000c0', name: 'Cora Lee', role: 'coordinator' };
  const guest = { id: 'guest:' + link, name: 'Morning desk', role: 'guest' };
  const service = { id: 'service', name: 'Orchestra service', role: 'service' };
  const at = '2026-12-21T10:00:00Z';
  const base = (sequence, kind, fields) => ({ schema_version: 1, sequence, operation_id: 'op-' + sequence, kind,
    created_at: at, ...fields });
  const lines = [
    base(1, 'question', { author: cora, text: 'What changes in the hand-over?' }),
    base(2, 'answer', { author: guest, link_id: link, text: 'The list moves.', trust: 'unreviewed' }),
    base(3, 'ack', { author: cora, text: 'Thanks.' }),
    base(4, 'note', { author: cora, points: { 'Morning hand-over': { status: 'covered', note: 'One list.' } },
      trust: 'unreviewed' }),
    base(5, 'summary', { author: cora, text: 'You want one list.', revision: 1,
      drafts: [{ kind: 'requirement', title: 'Hand-over list', text: 'Keep one list.', point: 'Morning hand-over' }],
      drafts_digest: 'c'.repeat(64), trust: 'unreviewed' }),
    base(6, 'correction', { author: guest, link_id: link, text: 'Two lists, really.', trust: 'unreviewed' }),
    base(7, 'summary', { author: cora, text: 'You want two lists.', revision: 2,
      drafts: [{ kind: 'requirement', title: 'Hand-over list', text: 'Keep two lists.', point: 'Morning hand-over' }],
      drafts_digest: 'd'.repeat(64), trust: 'unreviewed' }),
    base(8, 'item', { author: service, stable_id: 'iv-000000000002#7:0', item_kind: 'requirement',
      title: 'Hand-over list', text: 'Keep two lists.', point: 'Morning hand-over', source_summary_sequence: 7,
      evidence: 'orchestra:interview/iv-000000000002#7', provenance: 'answered by guest Morning desk, invited by Cora' }),
    base(9, 'items-complete', { summary_sequence: 7, drafts_digest: 'd'.repeat(64) }),
  ];
  const source = { enabled: true, may_invite: true, lines, last_sequence: 9, preparing: false,
    preparing_message: null, recovery_fault: null,
    notice: "Drafted by an automated assistant from a guest's answers. Read the whole text before accepting: it becomes a project record that agents act on.",
    confirmed_summary: { sequence: 7, revision: 2, text: 'You want two lists.', created_at: at, trust: 'unreviewed' },
    items: [{ sequence: 8, item_kind: 'requirement', title: 'Hand-over list', text: 'Keep two lists.', state: 'proposed',
      provenance: 'answered by guest Morning desk, invited by Cora' }],
    interview: { state: 'closed', label: 'Morning desk', intro: 'Hand over',
      links: [{ id: link, state: 'finished', inviter: 'usr_inviter', binding_confirmed_at: at }] } };
  const ctx = { me: { id: 'usr_inviter' }, projects: [{ id: 'north' }], href: (value) => '#' + value,
    api: { interview: async () => source, interviewAction: async () => ({}) } };
  const memberPage = await detail(ctx, { pid: 'north', iid: 'iv-000000000002' });
  const list = memberPage.all((node) => node.tagName === 'OL' && node.getAttribute('aria-label') === 'Interview messages');
  assert.equal(list.length, 1, memberPage.textContent);
  const rows = list[0].all((node) => node.tagName === 'LI').map((node) => node.textContent);
  assert.equal(rows.length, 7, rows.join(' | '));
  for (const text of ['What changes in the hand-over?', 'The list moves.', 'Thanks.', 'You want one list.',
    'Two lists, really.', 'You want two lists.']) {
    assert.ok(rows.some((row) => row.includes(text)), text + ' in ' + rows.join(' | '));
  }
  assert.ok(rows.some((row) => row.includes('Morning hand-over: covered') && row.includes('One list.')), rows.join(' | '));
  assert.ok(rows.every((row) => !row.includes('undefined')), rows.join(' | '));
  assert.ok(rows.every((row) => !row.includes('Orchestra service')), rows.join(' | '));
  assert.equal(rows.filter((row) => row.includes('(unreviewed)')).length, 5, rows.join(' | '));
  assert.equal(memberPage.all((node) => node.getAttribute('data-item') === '8').length, 1);
  process.exit(0);
}

if (scenario === 'member-recovery-fault') {
  // kittrial-5bb.673 r2 (agy F4): a reader who is not the inviter has no notices, and still sees the fault.
  const { detail } = await import(new URL('./views/interviews.js', appFile));
  const message = 'Morning desk’s confirmed items could not be prepared: the summary they confirmed is not the one in the interview. Ask an operator to look at it.';
  const source = { enabled: true, may_invite: true, lines: [], last_sequence: 5, notices: [], preparing: true,
    preparing_message: 'The confirmed items are being prepared', items: null, notice: null, confirmed_summary: null,
    recovery_fault: { link_id: link, since: '2026-12-21T10:00:00Z', message },
    interview: { state: 'open', label: 'Morning desk', intro: 'Hand over',
      links: [{ id: link, state: 'finished', inviter: 'usr_inviter', binding_confirmed_at: '2026-12-21T09:00:00Z' }] } };
  const ctx = { me: { id: 'usr_owner' }, projects: [{ id: 'north' }], href: (value) => '#' + value,
    api: { interview: async () => source, interviewAction: async () => ({}) } };
  const memberPage = await detail(ctx, { pid: 'north', iid: 'iv-000000000002' });
  const alerts = memberPage.all((node) => node.getAttribute('role') === 'alert').map((node) => node.textContent);
  assert.deepEqual(alerts, [message], memberPage.textContent);
  process.exit(0);
}

if (scenario === 'member-inviter-fault') {
  // kittrial-5bb.673 r3 (agy addendum a2): the inviter's notices carry the recovery fault; the items
  // part shows neither a second alert nor the 'being prepared' line that would contradict it.
  const { detail } = await import(new URL('./views/interviews.js', appFile));
  const message = 'Morning desk’s confirmed items could not be prepared: the summary they confirmed is not the one in the interview. Ask an operator to look at it.';
  const fault = { link_id: link, since: '2026-12-21T10:00:00Z', message };
  const source = { enabled: true, may_invite: true, lines: [], last_sequence: 5, preparing: true,
    notices: [{ ...fault, kind: 'recovery_fault', project: 'north', interview_id: 'iv-000000000002' }],
    preparing_message: 'The confirmed items are being prepared', items: null, notice: null, confirmed_summary: null,
    recovery_fault: fault,
    interview: { state: 'open', label: 'Morning desk', intro: 'Hand over',
      links: [{ id: link, state: 'finished', inviter: 'usr_inviter', binding_confirmed_at: '2026-12-21T09:00:00Z' }] } };
  const ctx = { me: { id: 'usr_inviter' }, projects: [{ id: 'north' }], href: (value) => '#' + value,
    api: { interview: async () => source, interviewAction: async () => ({}) } };
  const memberPage = await detail(ctx, { pid: 'north', iid: 'iv-000000000002' });
  assert.equal(memberPage.textContent.split(message).length - 1, 1, memberPage.textContent);
  assert.doesNotMatch(memberPage.textContent, /being prepared/);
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
} else if (scenario === 'confirm' || scenario === 'correct') {
  // Step 3c (kittrial-5bb.673): the end summary as text, "Fix something" and "Confirm".
  await send('The list');
  summary = { sequence: 7, revision: 1, text: '<i>One list</i>' };
  root = await boot(sessionHash);
  assert.match(root.textContent, /2 of 2 covered/);
  assert.ok(root.textContent.includes('<i>One list</i>'));
  assert.equal(root.querySelector('i'), null);
  if (scenario === 'correct') {
    const fix = root.querySelector('#interview-correction') || root.all((node) => node.getAttribute('id') === 'interview-correction')[0];
    assert.ok(fix, root.textContent);
    fix.value = 'Two lists, not one';
    const forms = root.all((node) => node.tagName === 'FORM');
    await forms[forms.length - 1].dispatch('submit');
    const sent = requests.filter((item) => item.path === endpoint + 'correct');
    assert.equal(sent.length, 1);
    assert.equal(sent[0].body.text, 'Two lists, not one');
    assert.ok(root.textContent.includes('Two lists, not one'));
  } else {
    await root.all((node) => node.getAttribute('data-action') === 'interview-confirm')[0].dispatch('click');
    assert.equal(confirmed.length, 1);
    assert.equal(confirmed[0].summary_sequence, 7);
    assert.match(root.textContent, /This interview is finished/);
    assert.ok(root.textContent.includes('Summary: <i>One list</i>'));
    assert.equal(root.querySelector('i'), null);
    assert.equal(root.querySelector('textarea'), null);
    assert.deepEqual([...sessionStorage.entries], []);
  }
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
