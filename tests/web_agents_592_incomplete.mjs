// kittrial-5bb.592 r5 (PM e): the Agents page says so, visibly, when the server answered complete:false, and says nothing
// when it answered complete:true or nothing. argv: shim URL, app.js URL, agents.js URL, complete (true|false|absent).
const [shimUrl, appUrl, agentsUrl, complete] = process.argv.slice(2);
await import(shimUrl);
globalThis.location = { hash: '' };
globalThis.history = { replaceState(_s, _t, url) { location.hash = url; } };
globalThis.window = { isSecureContext: false, addEventListener() {}, scrollTo() {} };
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));
const agent = (n, owner, ownerName) => ({ id: 'agt_' + n, name: 'Agent ' + n, display_name: 'Agent ' + n, owner, owner_display_name: ownerName,
  enabled: true, projects: [], coordinates: [], credentials: [], scopes: ['tasks'], scopes_source: 'set', attention: { state: 'idle', counts: { claimable: 0 } } });
const ROSTER = [agent(1, 'usr_admin', 'Admin'), agent(2, 'usr_admin', 'Admin'), agent(3, 'usr_cora', 'Cora Lee')];
const calls = [];
function transport(method, path) {
  const [p, q] = path.split('?');
  calls.push([method, p, Object.fromEntries(new URLSearchParams(q || ''))]);
  if (p === '/v1/agents' && method === 'GET') return Promise.resolve({ status: 200, data: Object.assign({ items: ROSTER, total: ROSTER.length, next_cursor: null, multiple_owners: true },
    complete === 'absent' ? {} : { complete: complete === 'true' }) });
  return Promise.resolve({ status: 200, data: { items: [] } });
}
const { createApi } = await import(new URL('./api.js', appUrl).href);
const view = await import(agentsUrl);
const out = {};
try {
  const ctx = { api: createApi(transport), href: (p) => '#' + p, go() {}, render() {}, refreshProjects: async () => {},
    me: { id: 'usr_admin', superuser: true }, projects: [], query: new URLSearchParams(''), currentView: () => 'v', rememberedProject: () => null, setQuery() {} };
  const page = await view.list(ctx);
  await settle(); await settle();
  const notice = page.all((e) => e.attributes['data-agents-incomplete'] !== undefined);
  out.notices = notice.map((e) => ({ text: e.textContent, role: e.attributes.role || null, hidden: !!e.attributes.hidden }));
  out.cards = page.all((e) => e.attributes['data-agent'] !== undefined).length;
} catch (error) { out.error = String(error && error.stack || error).slice(0, 500); }
console.log(JSON.stringify(out));
