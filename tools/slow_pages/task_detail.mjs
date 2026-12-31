// Synthetic loopback measurements. Start this from task_timing.py.
import '../../tests/web_dom_shim.mjs';
import { detail } from '../../web/js/views/task.js';
import { createApi } from '../../web/js/api.js';
import { createInterface } from 'node:readline';

async function measure({ port, token, tid }) {
  const calls = [];
  const start = performance.now();
  const now = () => Math.round(performance.now() - start);
  let active = 0;
  let activity;
  const api = createApi(async (method, path, headers) => {
    if (method !== 'GET') throw Error('Unexpected write');
    const item = { name: path.split('?')[0].split('/').pop(), start: now() };
    calls.push(item);
    active++;
    try {
      const response = await fetch('http://127.0.0.1:' + port + path, {
        headers: { ...headers, Authorization: 'Bearer ' + token }, redirect: 'error',
      });
      item.first = now();
      item.status = response.status;
      const raw = await response.arrayBuffer();
      item.end = now();
      item.bytes = raw.byteLength;
      return { status: response.status, data: JSON.parse(new TextDecoder().decode(raw)) };
    } finally {
      active--;
    }
  });
  const context = { api, me: { id: 'reader' }, href: p => p, go() {}, render() {}, setDirty() {} };
  const view = await detail(context, { pid: 'orch00', tid });
  const useful = now();
  const timeline = view.all(e => e.className === 'timeline')[0];
  while (active || !timeline?.children.length || !view.textContent.includes('No files on this task.') ||
         !view.textContent.includes('Lifecycle facts')) {
    if (timeline?.children.length && activity == null) activity = now();
    if (now() > 220000 || calls.some(c => c.status >= 400)) throw Error('Incomplete page');
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  const complete = now();
  return { calls, useful, activity: activity ?? complete, complete };
}

for await (const input of createInterface({ input: process.stdin })) {
  console.log(JSON.stringify(await measure(JSON.parse(input))));
}
