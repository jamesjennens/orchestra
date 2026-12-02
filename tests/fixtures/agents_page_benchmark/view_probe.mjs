import { pathToFileURL } from 'node:url';

const root = pathToFileURL(process.cwd() + '/');
await import(new URL('tests/web_dom_shim.mjs', root));
const base = process.env.TASK596_SITE_BASE;
globalThis.window = { isSecureContext: false };
globalThis.location = { origin: base };
const { createApi } = await import(new URL('web/js/api.js', root));
const { list } = await import(new URL('web/js/views/agents.js', root));

const token = process.env.TASK596_SITE_TOKEN;
const superuser = process.env.TASK596_SITE_SUPERUSER === 'yes';
const requests = [];
const origin = performance.now();
let pending = 0, lastDone = 0;
const api = createApi(async (method, path, headers, body) => {
  const started = performance.now();
  if (method !== 'GET') throw Error('unexpected write');
  const entry = { path };
  requests.push(entry);
  pending++;
  try {
    const response = await fetch(base + path, { method, headers: { ...headers, Authorization: 'Bearer ' + token }, body });
    const data = await response.json();
    entry.status = response.status;
    entry.ms = performance.now() - started;
    entry.items = data.items?.length ?? null;
    return { status: response.status, data };
  } finally {
    pending--;
    lastDone = performance.now();
  }
});

const ctx = {
  api, href: (path) => '#' + path, go() {}, render() {}, query: {},
  refreshProjects: async () => {},
  me: { id: process.env.TASK596_SITE_USER, superuser },
  projects: ['pp', 'qq', 'rr'].map((id) => ({ id, name: id, role: 'contributor' })),
};
const page = await list(ctx);
let cards = null;
while (performance.now() - origin < 35000) {
  const stamp = performance.now();
  if (cards === null && page.all((el) => el.attributes['data-agent']).length) cards = stamp - origin;
  if (cards !== null && pending === 0 && stamp - lastDone > 25) break;
  await new Promise((resolve) => setTimeout(resolve, 5));
}
if (cards === null || pending || requests.some((row) => row.status !== 200)) {
  throw Error(JSON.stringify({ cards, pending, requests }));
}
console.log(JSON.stringify({ route: 'dom', superuser, cards_ms: cards, settled_ms: lastDone - origin, requests }));
