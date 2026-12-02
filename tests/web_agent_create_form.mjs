// The Add-an-agent form of web/js/views/agents.js under Node with a stub api (no service).
// argv: shim URL, agents.js URL. Prints one JSON object of observations.
const [shimUrl, agentsUrl] = process.argv.slice(2);
const { Element, nodeList } = await import(shimUrl);
const originalQueryAll = Element.prototype.querySelectorAll;
Element.prototype.querySelectorAll = function (selector) {
  if (selector === 'input[name=project]:checked') return nodeList(this.all((e) => e.tagName === 'INPUT' && e.attributes.name === 'project' && e.checked));
  return originalQueryAll.call(this, selector);
};
Element.prototype.showModal = function showModal() { this.open = true; };
Element.prototype.close = function close() { this.open = false; };
Element.prototype.reset = function reset() { for (const e of this.all((x) => x.tagName === 'INPUT')) e.value = ''; };
globalThis.window = { isSecureContext: false };
globalThis.location = { origin: 'http://stub.invalid' };
const agents = await import(agentsUrl);
const created = [];
let releaseAgents; let releaseAccounts;
const agentsGate = new Promise((r) => { releaseAgents = r; });
const accountsGate = new Promise((r) => { releaseAccounts = r; });
const cred = (id, working = true) => ({ id, label: 'web: ' + id, scopes: ['read'], working, revoked: !working, created_at: '2026-10-01T00:00:00Z' });
const sample = [
  { id: 'agent_one', name: 'Kestrel', display_name: 'Kestrel', owner: 'u1', enabled: true, scopes: ['read'], scopes_source: 'stored', projects: [], working_directory: 'C:\\k', credentials: [cred('c1')] },
  { id: 'agent_three', name: 'Wren', display_name: 'Wren', owner: 'u1', enabled: true, scopes: ['read'], scopes_source: 'stored', projects: [], working_directory: 'C:\\w', credentials: [cred('c2'), cred('c3'), cred('c4'), cred('c5', false)] },
  { id: 'agent_unknown', name: 'Lark', display_name: 'Lark', owner: 'u1', enabled: true, scopes: null, scopes_source: 'none', projects: [], working_directory: 'C:\\l', credentials: [cred('c6')] },
  { id: 'agent_inferred', name: 'Pipit', display_name: 'Pipit', owner: 'u1', enabled: true, scopes: ['read'], scopes_source: 'inferred', projects: [], working_directory: 'C:\\p', credentials: [cred('c7')] },
  { id: 'agent_made', name: 'Swift', display_name: 'Swift', owner: 'u1', created_by: 'u2', created_by_display_name: 'Sam', enabled: true, scopes: ['read'], scopes_source: 'stored', projects: [], working_directory: 'C:\\s', credentials: [cred('c8')] },
];
const api = {
  // Paginated like the real GET /v1/agents (http_service.py agents_list): the page asks for
  // limit/cursor, and a bare call gets the unpaged full list the duplicate check probes.
  agents: async (params) => {
    await agentsGate;
    if (params && (params.limit !== undefined || params.cursor !== undefined || params.unconfirmed !== undefined)) {
      const limit = Number(params.limit) || sample.length;
      const start = params.cursor ? Number(params.cursor) : 0;
      const items = sample.slice(start, start + limit);
      return { items, total: sample.length, next_cursor: start + limit < sample.length ? String(start + limit) : null };
    }
    return { items: sample, total: sample.length, next_cursor: null };
  },
  accounts: async () => { await accountsGate; return { items: [{ id: 'u1', username: 'olive' }, { id: 'u2', username: 'sam' }] }; },
  agentHistory: async () => ({ items: [] }),
  createAgent: async (body) => { created.push(body); return { agent: { id: 'agent_1', name: body.name, tool: body.tool || null, projects: [] }, credential: { id: 'cred_n', secret: 'orc_NEW_SECRET' } }; },
  agentCertificate: async () => null,
  agent: async (id) => sample.find((a) => a.id === id),
};
const ctx = { api, me: { id: 'u1', superuser: true }, projects: [], href: (p) => '#' + p, go() {}, query: {}, render() {}, refreshProjects: async () => {} };
const tick = () => new Promise((r) => setTimeout(r, 20));
const early = await agents.list(ctx);
const shape = (page) => [...page.childNodes].map((c) => (c.tagName || '') + ':' + (c.getAttribute && (c.getAttribute('data-agents-host') !== null ? 'host' : c.getAttribute('class')) || ''));
const out = {};
out.structureAtOnce = early.all((e) => e.getAttribute('data-agents-loading') !== null).length === 1
  && early.querySelector('#a-name') !== null && early.querySelector('#a-owner') !== null;
out.ownerChoiceStartsWithYourAccount = early.querySelector('#a-owner').all((e) => e.tagName === 'OPTION').length === 1;
const orderBefore = shape(early).join('|');
releaseAgents(); releaseAccounts(); await tick(); await tick();
out.sameOrderAfterTheAgentsArrive = shape(early).join('|') === orderBefore;
out.placeholderReplacedInPlace = early.all((e) => e.getAttribute('data-agents-loading') !== null).length === 0
  // kittrial-5bb.630: one table row (`TR[data-agent]`) per agent; the details rows hold more `data-agent` DIVs, not counted here.
  && early.all((e) => e.tagName === 'TR' && e.getAttribute('data-agent') !== null).length === sample.length;
out.accountsFillTheOwnerChoiceInPlace = early.querySelector('#a-owner').all((e) => e.tagName === 'OPTION').length === 2;
// kittrial-5bb.630: an agent is a table row (TR[data-agent]); its old card is the DIV[data-agent] inside the details row
// that opens when the row's name button is clicked (or by itself when needsDetails). `row(id)` is that card, so the
// card-level checks below are unchanged; `tableRow(id)` is the TR; `openRow(id)` clicks the name button when closed.
const tableRow = (id) => early.all((e) => e.tagName === 'TR' && e.getAttribute('data-agent') === id)[0];
const row = (id) => early.all((e) => e.tagName === 'DIV' && e.getAttribute('data-agent') === id)[0];
const openRow = async (id) => { if (!row(id)) { await tableRow(id).all((e) => e.getAttribute('data-open-row') === id)[0].dispatch('click'); await tick(); } };
const details = (id) => row(id).all((e) => e.getAttribute('data-agent-details') === id)[0];
const outside = (id) => { const d = details(id); return row(id).textContent.replace(d.textContent, ''); };
// kittrial-5bb.630: "closed by itself" is now "its details row is not opened by itself"; opened ones have the details open.
out.oneWorkingCredentialKeepsDetailsClosed = row('agent_one') === undefined && tableRow('agent_one').getAttribute('class') !== 'open';
out.severalWorkingCredentialsOpenDetails = row('agent_three') !== undefined && details('agent_three').getAttribute('open') !== null;
out.rowSaysHowManyWork = /3 working credentials/.test(row('agent_three').all((e) => e.getAttribute('data-credential-count') !== null)[0].textContent);
out.everyWorkingCredentialHasItsRevoke = ['c2', 'c3', 'c4'].every((c) => row('agent_three').all((e) => e.getAttribute('data-credential') === c)[0]
  .all((e) => e.tagName === 'BUTTON' && e.textContent === 'Revoke').length === 1)
  && row('agent_three').all((e) => e.getAttribute('data-credential') === 'c5')[0].all((e) => e.tagName === 'BUTTON' && e.textContent === 'Revoke').length === 0;
// kittrial-5bb.630: the closed table row shows neither folder setup nor the resume prompt; open it to see the card.
out.closedRowHasNoDetailsContent = !tableRow('agent_one').textContent.includes('Resume prompt') && !tableRow('agent_one').textContent.includes('Projects:');
await openRow('agent_one');
out.rowKeepsOnlyTheKeyAction = outside('agent_one').includes('Set up folder') && !outside('agent_one').includes('Resume prompt') && !outside('agent_one').includes('Projects:');
out.detailsHoldTheRest = details('agent_one').textContent.includes('Resume prompt') && details('agent_one').textContent.includes('Projects:');
// What the closed Details would hide must open them (the instruction is not cosmetic).
const opens = (id, needle) => details(id).getAttribute('open') !== null && details(id).textContent.includes(needle);
out.unknownScopesOpenDetailsWithTheInstruction = opens('agent_unknown', 'Nothing says what this agent may do');
out.inferredScopesOpenDetailsWithTheNotice = opens('agent_inferred', 'inferred from working credentials');
out.aDifferentCreatorOpensDetailsWithTheNote = opens('agent_made', 'That superuser saw the first secret');
const page = early;
const tool = page.querySelector('#a-tool');
const dir = page.querySelector('#a-dir');
Object.assign(out, {
  toolValue: tool.value,
  toolPlaceholder: tool.attributes.placeholder || '',
  toolHint: page.querySelector('#a-tool-hint').textContent,
  dirHint: page.querySelector('#a-dir-hint').textContent,
  pageText: page.textContent,
});
for (const a of sample) await openRow(a.id); // kittrial-5bb.630: the owner and id lines are in the opened card
// kittrial-5bb.561 r2: rows show owner id + agent id; Mine/All is caller-level (stable
// across pages); the duplicate-name check probes every name that account uses.
out.ownerLabelsShowOwnerPlusId = sample.every((a) => row(a.id).all((e) => e.attributes['data-agent-owner'] !== undefined).length === 1
  && row(a.id).all((e) => e.attributes['data-agent-owner'] !== undefined)[0].attributes['data-agent-owner'] === a.owner
  && row(a.id).textContent.includes(a.owner) && row(a.id).textContent.includes(a.id));
out.mineFilterShownToSuperuser = early.all((e) => e.attributes['data-mine-filter'] !== undefined).length === 1;
out.mineFilterHiddenWithOneOwner = agents.showMineFilter({ me: { id: 'u1', superuser: false } }, sample) === false
  && agents.showMineFilter({ me: { id: 'u1', superuser: false } }, [...sample, { ...sample[0], owner: 'u2' }]) === true
  && agents.showMineFilter({ me: { id: 'u1', superuser: true } }, sample) === true;
out.duplicateWarnsWithOwnerAndConfirm = (() => {
  const dup = agents.duplicateNamed(sample, 'kestrel');
  return dup && dup.id === 'agent_one' && /already used by/.test(agents.duplicateWarning(dup)) && /u1/.test(agents.duplicateWarning(dup)) && /agent_one/.test(agents.duplicateWarning(dup)) && /Create/.test(agents.duplicateWarning(dup));
})();
out.noHintForFreshAgent = agents.disableNotDeleteHint(sample[0]) === null;
out.hintForActedAgent = (() => {
  const hint = agents.disableNotDeleteHint({ ...sample[0], last_seen_at: '2026-01-01T00:00:00Z' });
  return hint !== null && /disable it instead/.test(hint.textContent);
})();
page.querySelector('#a-name').value = 'Kestrel';
const form = page.all((e) => e.tagName === 'FORM' && e.querySelector('#a-name'))[0];
const pendingSubmit = form.dispatch('submit');
for (let i = 0; i < 200 && document.body.all((e) => e.tagName === 'DIALOG').length === 0; i += 1) await new Promise((r) => setTimeout(r, 25));
out.duplicateNameAsksFirst = /already used by/.test((document.body.all((e) => e.tagName === 'DIALOG')[0] || {}).textContent || '')
  && /every agent name that account uses/.test((document.body.all((e) => e.tagName === 'DIALOG')[0] || {}).textContent || '');
for (const d of document.body.all((e) => e.tagName === 'DIALOG')) {
  const yes = d.all((e) => e.tagName === 'BUTTON' && e.textContent === 'Create anyway')[0];
  if (yes) await yes.dispatch('click');
}
await pendingSubmit;
await new Promise((r) => setTimeout(r, 300));
out.sentTool = created.length ? created[0].tool : null;
const dialog = document.body.all((e) => e.tagName === 'DIALOG')[0];
const dialogText = dialog ? dialog.textContent : '';
out.createDialogSaysYouNeedNotSaveItNow = /You do not need to save this now/.test(dialogText) && /Set up folder/.test(dialogText) && /coordinator grant/.test(dialogText);
out.createDialogSaysSaveAndNeverPasteInAChat = /Save this secret now, in the file named below\./.test(dialogText) && /Never paste it into a chat\./.test(dialogText);
console.log(JSON.stringify(out));
