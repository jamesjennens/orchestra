import assert from 'node:assert/strict';
import './web_dom_shim.mjs';
import { detail } from '../web/js/views/task.js';
import { createApi } from '../web/js/api.js';

for (const refuse of [false, true]) {
  const calls = [];
  let accept;
  let reads = 0;
  const gate = new Promise(resolve => { accept = resolve; });
  const api = createApi(async (method, path, headers) => {
    calls.push(path);
    if (path.endsWith('/brief')) return gate;
    if (path.includes('/history')) return { status: 200, data: {
      get items() { reads++; return [{ kind: 'comment', body: 'Only after acceptance.' }]; },
      next_cursor: null,
    } };
    if (path.endsWith('/files')) return { status: 200, data: { items: [] } };
    assert.equal(headers.Prefer, 'return=minimal');
    return { status: 200, data: { id: 'pp', role: 'viewer', name: 'Sample' } };
  });
  const pending = detail({ api, me: { id: 'viewer' }, href: p => p }, {pid: 'pp', tid: 'pp-a'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 3, 'project, brief and activity must start together');
  assert.equal(reads, 0);
  if (refuse) {
    accept({ status: 403, data: { error: { message: 'Refused' } } });
    await assert.rejects(pending, /Refused/);
    assert.equal(reads, 0);
  } else {
    accept({ status: 200, data: { task: { id: 'pp-a', title: 'Sample', status: 'open' },
      review: { state: 'none' } } });
    const root = await pending;
    await new Promise(resolve => setImmediate(resolve));
    assert.match(root.textContent, /Only after acceptance/);
    assert.equal(reads, 1);
  }
  assert.equal(calls.filter(path => path.includes('/history')).length, 1);
}
