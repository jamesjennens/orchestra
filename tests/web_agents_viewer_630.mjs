// kittrial-5bb.630 J5: start the whole app at #/agents for one viewer and list every text node or attribute that says
// null or undefined, with its parent, and the header's who box. argv: shim URL, app.js URL, session shape (JSON).
// tests/test_agents_viewer_630.py runs it for each viewer shape.
const [shimUrl, appUrl, shapeJson] = process.argv.slice(2);
const { document: doc } = await import(shimUrl).then(() => ({ document: globalThis.document }));
globalThis.location = { hash: '#/agents', origin: 'https://here', reload() {} };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; }, pushState(_s, _t, url) { location.hash = url; } };
const listeners = {};
globalThis.window = { isSecureContext: false, addEventListener(t, f) { (listeners[t] = listeners[t] || []).push(f); }, scrollTo() {} };
doc.addEventListener = () => {}; doc.visibilityState = 'visible';
class Storage { constructor() { this.m = new Map(); } getItem(k) { return this.m.has(k) ? this.m.get(k) : null; } setItem(k, v) { this.m.set(k, String(v)); } removeItem(k) { this.m.delete(k); } }
globalThis.localStorage = new Storage(); globalThis.sessionStorage = new Storage();
const shape = JSON.parse(shapeJson);
const agent = (n) => ({ id: 'agt_' + n, name: 'agent-' + n, display_name: 'agent-' + n, owner: shape.user.id, enabled: true,
  projects: [], coordinates: [], credentials: [], scopes: ['tasks'], scopes_source: 'set', attention: { state: 'idle', counts: { claimable: 0 } } });
const calls = [];
function transport(method, path) {
  const [p] = path.split('?');
  calls.push(method + ' ' + p);
  let data = { items: [] };
  if (p === '/v1/sessions/current') data = shape;
  else if (p === '/v1/agents' && method === 'GET') data = { items: [agent(1), agent(2)], total: 2, next_cursor: null, multiple_owners: false };
  else if (p === '/v1/health' || p === '/v1/version') data = { status: 'ok' };
  return Promise.resolve({ status: 200, data, headers: {} });
}
const app = await import(appUrl);
const root = doc.createElement('div');
await app.start(root, { transport });
for (let i = 0; i < 10; i += 1) await new Promise((r) => setTimeout(r, 20));
const hits = [];
(function walk(node, path) {
  for (const c of node._childNodes || []) {
    if (!c.tagName && /\bnull\b|\bundefined\b/.test(c.data || '')) hits.push({ text: c.data, parent: path + '>' + node.tagName + (node.className ? '.' + String(node.className).split(' ').join('.') : '') });
    if (c.tagName) walk(c, path + '>' + node.tagName);
  }
})(root, '');
const attrs = [];
(function walkA(node) { for (const c of node._childNodes || []) { if (c.tagName) { for (const [k, v] of Object.entries(c.attributes || {})) if (/\bnull\b|\bundefined\b/.test(String(v))) attrs.push([c.tagName, k, v]); walkA(c); } } })(root);
const who = root.all((e) => e.attributes.class === 'who' || e.className === 'who')[0];
const whoText = who ? who.all((e) => e.tagName === 'DIV' || e.tagName === 'SPAN').map((e) => e._childNodes.filter((c) => !c.tagName).map((c) => c.data).join('')).filter((s) => s !== '') : null;
console.log(JSON.stringify({ hits, attrs, who: whoText, agentsRead: calls.includes('GET /v1/agents') }));
