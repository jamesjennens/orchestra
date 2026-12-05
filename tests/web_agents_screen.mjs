// Runs the Agents page of web/js/views/agents.js under Node against a real http_service (started by
// tests/test_http_agents.py). No browser: tests/web_dom_shim.mjs gives dom.js and ui.js what they use.
// Prints one JSON object of observations; the Python test asserts on it.
//
// argv: shim URL, api.js URL, agents.js URL, base URL, project id, then name=userId=token triples.
const [shimUrl, apiUrl, agentsUrl, base, project, ...people] = process.argv.slice(2);
const { Element } = await import(shimUrl);
// What the page's dialogs need beyond the shim: a dialog opens and closes. The shim itself
// already provides ChildNode.replaceWith, so this file no longer patches it onto Element.
Element.prototype.showModal = function showModal() { this.open = true; };
Element.prototype.close = function close() { this.open = false; return this.dispatch('close'); };
globalThis.window = globalThis.window || { isSecureContext: false };
globalThis.location = globalThis.location || { origin: base };
const { createApi } = await import(apiUrl);
const view = await import(agentsUrl);

const sent = [];
// Requests the page has in flight. The page redraws itself when its reads answer, and nothing tells
// a caller when; a fixed wait was too short on a slow machine (seen once in CI: the list was read
// before it was drawn). Waiting is for the requests to end, not for a time.
let inFlight = 0;
function person(spec) {
  const [name, id, token] = spec.split('=');
  const transport = async (method, path, headers, body) => {
    if (method !== 'GET') sent.push([name, method, path.replace(/agent_[0-9a-f]+/, 'AGENT').replace(/cred_[0-9a-f]+/, 'CRED'), body ? JSON.parse(body) : null]);
    inFlight += 1;
    let response, text;
    try {
      response = await fetch(base + path, { method, headers: { ...headers, Authorization: 'Bearer ' + token }, body });
      text = await response.text();
    } finally { inFlight -= 1; }
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = null; }
    return { status: response.status, data };
  };
  return [name, { api: createApi(transport), href: (path) => '#' + path, go() {}, query: {}, render() {}, refreshProjects: async () => {},
    me: { id, superuser: name === 'admin' }, projects: [{ id: project, name: 'Alpha', role: 'contributor' }] }];
}
const who = Object.fromEntries(people.map(person));
const out = {};
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// Until no request has been in flight for a moment (at most 30 seconds).
async function settle() {
  let quiet = 0;
  for (let i = 0; i < 1200 && quiet < 6; i += 1) { await pause(25); quiet = inFlight === 0 ? quiet + 1 : 0; }
}
// Until the page has asked for confirmation (at most 15 seconds).
async function untilAsked(before) {
  for (let i = 0; i < 600 && dialogs().length <= before; i += 1) await pause(25);
}
const dialogs = () => document.body.all((e) => e.tagName === 'DIALOG');
const closeDialogs = async () => { for (const d of dialogs()) { await d.close(); d.remove(); } };
const button = (root, label) => root.all((e) => e.tagName === 'BUTTON' && e.textContent === label)[0];
// kittrial-5bb.348: one action per screen; the issue button is on the wizard's "Save your secret" screen.
const secretScreen = (dialog) => { dialog.wizard.show('secret'); return dialog; };
// Presses something that asks for confirmation, answers the dialog with `answer`, and waits for the page.
async function pressAndConfirm(control, type, answer) {
  const before = dialogs().length;
  const pending = control.dispatch(type);
  await untilAsked(before);
  const asked = dialogs().slice(-1)[0];
  const said = asked ? asked.textContent : null;
  if (asked) await button(asked, answer).dispatch('click');
  await pending;
  await settle();
  return said;
}
// kittrial-5bb.630 J2: an agent's card is in its side panel, one agent at a time. Opening it is synchronous (the row's
// name button), so a lookup opens the panel of the agent it names first, then finds the card there.
const openPanelOf = (page, name) => {
  const b = page.all((e) => e.tagName === 'BUTTON' && e.attributes['data-open-row'] !== undefined && e.textContent === name)[0];
  if (b && b.attributes['aria-expanded'] !== 'true') b.dispatch('click');
};
const block = (page, name) => { openPanelOf(page, name); return page.all((e) => e.tagName === 'DIV' && e.attributes['data-agent']).find((e) => e.all((x) => x.tagName === 'H3')[0].textContent === name) || null; };
function seen(page, name) {
  const root = block(page, name);
  if (!root) return null;
  const line = root.all((e) => e.attributes['data-scopes'] !== undefined && e.attributes['data-scopes-source'] !== undefined)[0];
  const banner = root.all((e) => e.attributes['data-scopes-differ'])[0];
  const panel = root.all((e) => e.attributes['data-panel'] === 'agent-scopes')[0];
  return {
    scopes: line ? line.attributes['data-scopes'] : null, source: line ? line.attributes['data-scopes-source'] : null,
    line: line ? line.textContent : null, differ: banner ? banner.attributes['data-scopes-differ'] : null,
    panelText: panel ? panel.textContent : null,
    summary: panel ? panel.all((e) => e.tagName === 'SUMMARY')[0].textContent : null,
    rows: panel ? panel.all((e) => e.tagName === 'LI' && e.attributes['data-credential']).map((li) => ({
      working: li.attributes['data-working'], differs: li.attributes['data-differs'], text: li.textContent,
      buttons: li.all((e) => e.tagName === 'BUTTON').map((b) => b.textContent) })) : null,
    boxes: panel ? Object.fromEntries(panel.all((e) => e.tagName === 'INPUT').map((i) => [i.value, [Boolean(i.checked), Boolean(i.disabled)]])) : null,
  };
}

const form = (page, name) => block(page, name).all((e) => e.attributes['data-panel'] === 'agent-scopes')[0].all((e) => e.tagName === 'FORM')[0];
const ownerLabel = (page, name) => {
  const root = block(page, name);
  if (!root) return null;
  const line = root.all((e) => e.attributes['data-agent-owner'] !== undefined)[0];
  return line ? line.textContent : null;
};
const boxes = (page, name) => { const root = block(page, name); return root ? Object.fromEntries(root.all((e) => e.tagName === 'INPUT' && e.attributes.name === 'scope').map((i) => [i.value, i])) : {}; };
// J2: the names shown are the table's rows (the cards' headings are only in the open panel).
const shownNames = (page) => page.all((e) => e.tagName === 'BUTTON' && e.attributes['data-open-row'] !== undefined).map((e) => e.textContent);
// kittrial-5bb.630 J2: nothing to open up front; each card lookup opens its agent's panel (openPanelOf).
async function openRows() { await settle(); }
async function open(ctx) { const page = await view.list(ctx); await settle(); await openRows(page); return page; }

// A caller with more than one page gets the filter answer in that page.
// No speculative full-roster request and no reload.
{
  const me = who.alex.me;
  const paged = [];
  const ctx = { ...who.alex, api: { ...who.alex.api, agents: async (query) => {
    paged.push(query || null);
    // kittrial-5bb.630: the page follows next_cursor to the end, so the stub ends after its second page.
    const second = Boolean(query && query.cursor);
    return {
      items: [{ id: second ? 'agent_synthetic_2' : 'agent_synthetic', owner: me.id, name: second ? 'Second page' : 'First page', projects: [],
        enabled: true, scopes: ['read'], credentials: [] }],
      total: 2, next_cursor: second ? null : 'later', multiple_owners: false,
    };
  } } };
  const page = await open(ctx);
  out.pagedOwnerRequests = paged;
  out.pagedOwnerRows = page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined).map((e) => e.attributes['data-agent']);
  out.pagedOwnerCount = (page.all((e) => e.attributes['data-agent-pages'] === 'top')[0] || {}).textContent || null;
  out.pagedOwnerMineFilter = page.all((element) => element.attributes['data-mine-filter'] !== undefined).length;
}

// kittrial-5bb.561: rows show their owner account plus the agent id; the Mine/All filter
// (default Mine) shows only when the loaded rows carry more than one owner or the viewer
// is a superuser; the disable hint needs has-act (last_seen_at), not history.
{
  const page = await open(who.alex);
  out.ownerFilter = page.all((e) => e.attributes['data-filter'] === 'unconfirmed-scopes').length > 0;
  out.mineFilterHiddenForOneOwner = page.all((e) => e.attributes['data-mine-filter'] !== undefined).length;
  out.rowOwnerLines = {
    Kestrel: ownerLabel(page, 'Kestrel'), Wren: ownerLabel(page, 'Wren'), Lone: ownerLabel(page, 'Lone'),
  };
  out.first = { Kestrel: seen(page, 'Kestrel'), Wren: seen(page, 'Wren'), Lone: seen(page, 'Lone') };

  // 2. The harmed one: the credential that allows the four is revoked there, without a new secret first.
  //    Answered "Cancel" first: nothing is sent.
  const anyRow = () => block(page, 'Wren').all((e) => e.tagName === 'LI' && e.attributes['data-credential']).find((li) => li.textContent.includes('tasks'));
  await pressAndConfirm(button(anyRow(), 'Revoke'), 'click', 'Cancel');
  out.cancelRevokeSent = sent.length;
  const wrong = block(page, 'Wren').all((e) => e.tagName === 'LI' && e.attributes['data-credential']).find((li) => li.textContent.includes('tasks'));
  out.revokeAsked = await pressAndConfirm(button(wrong, 'Revoke'), 'click', 'Revoke');
  out.afterRevoke = seen(page, 'Wren');
  await button(block(page, 'Wren'), 'Set up folder').dispatch('click');
  await settle();
  out.ownerInferredAsked = await pressAndConfirm(button(secretScreen(dialogs().slice(-1)[0]), 'Issue a new secret'), 'click', 'Cancel');
  await closeDialogs();
  out.ownerInferredSaveText = form(page, 'Wren').textContent;
  out.ownerInferredSaveAsked = await pressAndConfirm(form(page, 'Wren'), 'submit', 'Cancel');
  await closeDialogs();

  // 3. Nothing ticked: said, and nothing is sent.
  const before = sent.length;
  for (const input of Object.values(boxes(page, 'Lone'))) input.checked = false;
  await form(page, 'Lone').dispatch('submit');
  await settle();
  out.noneTicked = { said: form(page, 'Lone').all((e) => e.attributes.role === 'alert')[0].textContent, sent: sent.length - before, dialogs: dialogs().length };

  // 4. The one with nothing that says: reading is ticked alone; saved, it has a new secret and its scopes.
  const lone = await open(who.alex);
  out.loneAsked = await pressAndConfirm(form(lone, 'Lone'), 'submit', 'Issue new secret');
  out.loneDialog = dialogs().filter((d) => d.all((e) => e.attributes['data-secret-file-text'] === 'true').length === 1).length;
  await closeDialogs();
  out.afterChoice = seen(lone, 'Lone');

  // 5. Its account gives Kestrel more; "Cancel" sends nothing.
  boxes(lone, 'Kestrel').tasks.checked = true;
  const cancelled = sent.length;
  await pressAndConfirm(form(lone, 'Kestrel'), 'submit', 'Cancel');
  out.cancelSent = sent.length - cancelled;
  boxes(lone, 'Kestrel').tasks.checked = true;
  out.widenAsked = await pressAndConfirm(form(lone, 'Kestrel'), 'submit', 'Issue new secret');
  await closeDialogs();
  out.afterWiden = seen(lone, 'Kestrel');
}
// 6. A superuser who is not its account: what it does not have cannot be ticked; taking away can.
// kittrial-5bb.561 r2: Mine hides another owner's rows, All shows every row. Both are read from the DOM — never
// hard-coded. kittrial-5bb.636: the superuser lands on All (the default) and Mine is one click away; the Mine
// observations below are taken after that click.
{
  const page = await open(who.admin);
  out.allPressedByDefault = (page.all((e) => e.attributes['data-mine-choice'] === 'All')[0] || { attributes: {} }).attributes['aria-pressed'] || null;
  out.adminShownByDefault = page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined).map((e) => e.attributes['data-agent']).sort();
  const mineChoice = page.all((e) => e.attributes['data-mine-choice'] === 'Mine')[0];
  if (mineChoice) { await mineChoice.dispatch('click'); await settle(); }
  const pressedMine = (page.all((e) => e.attributes['data-mine-choice'] === 'Mine')[0] || {}).attributes || {};
  out.mineFilterShownToSuperuser = page.all((e) => e.attributes['data-mine-filter'] !== undefined).length;
  out.pressedMineOnly = pressedMine['aria-pressed'];
  out.mineDefaultChoice = (page.all((e) => e.attributes['data-mine-choice'] === 'Mine')[0] || {}).textContent
    || (page.all((e) => e.attributes['data-mine-choice'] === 'All')[0] || {}).textContent || null;
  out.adminShownUnderMine = page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined).map((e) => e.attributes['data-agent']).sort();
  out.mineShownUnderMine = [...out.adminShownUnderMine];
  out.mineCountLine = (page.all((e) => e.attributes['data-agent-pages'] !== undefined)[0] || {}).textContent || null;
  out.admin = seen(page, 'Kestrel');
  out.kestrelHiddenUnderMine = block(page, 'Kestrel') === null;
  out.wrenHiddenUnderMine = block(page, 'Wren') === null;
  const adminSetupStart = async () => {
    await page.all((e) => e.attributes['data-mine-choice'] === 'All')[0].dispatch('click');
    await settle();
  };
  await adminSetupStart();
  await openRows(page); // kittrial-5bb.630: rows that the All view added
  out.adminShownUnderAll = page.all((e) => e.tagName === 'TR' && e.attributes['data-agent'] !== undefined).map((e) => e.attributes['data-agent']).sort();
  out.pressedAllOnly = page.all((e) => e.attributes['data-mine-choice'] === 'All')[0].attributes['aria-pressed'];
  out.adminAfterAllShowsWren = seen(page, 'Wren') !== null;
  out.adminAfterAll = seen(page, 'Kestrel');
  out.adminUnknownAfterAll = { boxes: seen(page, 'Dove') ? seen(page, 'Dove').boxes : null,
    ownerChoice: block(page, 'Dove') ? block(page, 'Dove').all((e) => e.attributes['data-owner-choice']).length : null,
    save: block(page, 'Dove') ? Boolean(button(block(page, 'Dove'), 'Save and issue a new secret')) : null };
  out.adminInferred = { boxes: seen(page, 'Wren').boxes,
    ownerChoice: block(page, 'Wren').all((e) => e.attributes['data-owner-choice']).length,
    save: Boolean(button(block(page, 'Wren'), 'Save and issue a new secret')) };
  boxes(page, 'Kestrel').tasks.checked = false;
  // Ticked by hand all the same: a disabled box is not sent.
  boxes(page, 'Kestrel').reviews.checked = true;
  await pressAndConfirm(form(page, 'Kestrel'), 'submit', 'Issue new secret');
  await closeDialogs();
  out.afterNarrow = seen(page, 'Kestrel');
  const unknown = block(page, 'Dove');
  out.adminUnknown = { boxes: seen(page, 'Dove').boxes,
    ownerChoice: unknown.all((e) => e.attributes['data-owner-choice']).length,
    save: Boolean(button(unknown, 'Save and issue a new secret')) };
  await button(block(page, 'Wren'), 'Set up folder').dispatch('click');
  await settle();
  const inferredDialog = secretScreen(dialogs().slice(-1)[0]);
  out.adminInferredSetup = {
    needed: inferredDialog.all((e) => e.attributes['data-scopes-needed']).length,
    issue: Boolean(button(inferredDialog, 'Issue a new secret')),
  };
  await closeDialogs();
  out.adminInferredSetupAfterAll = out.adminInferredSetup;
  const filter = page.all((e) => e.attributes['data-filter'] === 'unconfirmed-scopes')[0];
  filter.checked = true;
  await filter.dispatch('change');
  await settle();
  out.adminUnconfirmed = shownNames(page).sort();
  out.adminUnconfirmedNote = (page.all((e) => e.attributes['data-audit-note'] !== undefined)[0] || {}).textContent || null;
  out.adminUnconfirmedAfterAll = out.adminUnconfirmed;
}
// 7. "Set up folder": a plain new secret says what it carries; where nothing says, it sends to the card.
{
  const page = await open(who.alex);
  for (const name of ['Kestrel', 'Dove']) {
    await button(block(page, name), 'Set up folder').dispatch('click');
    await settle();
    const dialog = secretScreen(dialogs().slice(-1)[0]);
    const issue = button(dialog, 'Issue a new secret');
    const entry = { needed: dialog.all((e) => e.attributes['data-scopes-needed']).length, issue: Boolean(issue) };
    if (issue) {
      entry.asked = await pressAndConfirm(issue, 'click', 'Issue new secret');
      entry.carries = dialog.all((e) => e.attributes['data-scopes'] !== undefined).map((e) => [e.attributes['data-scopes'], e.textContent]);
      entry.older = dialog.all((e) => e.tagName === 'LI' && e.textContent.includes('allows')).length;
    }
    out['setup' + name] = entry;
    await closeDialogs();
  }
}
// An older service omits scope metadata. Exercise the actual dialog and confirmation,
// cancel without issuing anything: the page must not promise scopes it cannot know.
{
  const legacy = { ...who.alex, api: { ...who.alex.api, agent: async (id) => {
    const current = await who.alex.api.agent(id);
    for (const key of ['scopes', 'scopes_source', 'scopes_differ']) delete current[key];
    return current;
  } } };
  const page = await open(legacy);
  await button(block(page, 'Kestrel'), 'Set up folder').dispatch('click');
  await settle();
  out.olderAsked = await pressAndConfirm(button(secretScreen(dialogs().slice(-1)[0]), 'Issue a new secret'), 'click', 'Cancel');
  await closeDialogs();
}
// 8. Records the page must not fall over: no lists, lists of the wrong things, an older service.
out.odd = [
  {}, { scopes: null, scopes_source: 'unknown' }, { scopes: ['read'], credentials: 'x' }, { scopes: ['read'], credentials: [null, 5, { scopes: 'x', working: true }, { working: true }] },
  { scopes_source: 'unknown', credentials: [{ scopes: ['read'], revoked: false }, { scopes: 7, revoked: false }] }, { scopes: 'read', scopes_differ: 5, credentials: {} },
].map((raw) => { try { const line = view.scopesLine(raw); return [view.otherCredentials(raw).length, line ? line.attributes['data-scopes'] : null]; } catch (error) { return 'threw: ' + error.message; } });
// 9. kittrial-5bb.511: machine and notes show to the owner only (empty field shows nothing,
// plain text inside <bdi>); the folder form uses a single-line Notes input with the required
// hint, sends only what changed, clears stale field errors, and shows server refusals under
// the offending field.
{
  let page = await open(who.alex);
  const kid = block(page, 'Kestrel').attributes['data-agent'];
  const detailsOf = (p, name, id) => block(p, name).all((e) => e.tagName === 'DETAILS' && e.className === 'deliver' && e.all((x) => x.attributes.id === id).length > 0)[0];
  const formOf = (p) => block(p, 'Kestrel').all((e) => e.tagName === 'FORM' && e.all((x) => x.attributes.id === 'mc-' + kid).length > 0)[0];
  const fieldOf = (p, id) => formOf(p).all((e) => e.attributes.id === id)[0];
  const lineInfo = (el) => {
    if (!el) return null;
    const kids = Array.from(el.children);
    return {
      text: el.textContent,
      ownInnerHTML: Object.prototype.hasOwnProperty.call(el, 'innerHTML'),
      childTags: kids.map((c) => c.tagName),
      bdis: kids.map((c) => ({
        tag: c.tagName,
        ownInnerHTML: Object.prototype.hasOwnProperty.call(c, 'innerHTML'),
        childElementCount: c.childElementCount,
        nodeCount: c._childNodes.length,
        firstIsElement: c._childNodes[0] instanceof Element,
        text: c.textContent,
      })),
    };
  };
  // Empty fields on Wren (no machine or notes recorded) render nothing.
  const wrenLine = block(page, 'Wren').all((e) => e.attributes['data-machine-notes'] !== undefined)[0] || null;
  out.emptyMachineNotesCount = wrenLine ? 1 : 0;
  out.emptyMachineNotesText = wrenLine ? wrenLine.textContent : null;
  out.machineNotesText = block(page, 'Kestrel').all((e) => e.attributes['data-machine-notes'] !== undefined).map((e) => e.textContent)[0] || null;
  const ownerDetails = detailsOf(page, 'Kestrel', 'mc-' + kid);
  out.ownerFolderSummary = ownerDetails ? ownerDetails.all((e) => e.tagName === 'SUMMARY')[0].textContent : null;
  const notesInput = fieldOf(page, 'nt-' + kid);
  out.notesControl = notesInput ? [notesInput.tagName, notesInput.attributes.type || null] : null;
  out.notesHint = (formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-hint')[0] || {}).textContent || null;
  const toastTexts = (critOnly = false) => document.body.all((e) => {
    const cls = (e.className || '').split(/\s+/);
    return cls.includes('toast') && (!critOnly || cls.includes('crit'));
  }).map((e) => e.textContent);
  let before = sent.length;
  await formOf(page).dispatch('submit');
  out.unchangedToast = toastTexts().slice(-1)[0] || null;
  await settle();
  out.unchangedSent = sent.length - before;
  // NOTE-1: tab and NBSP are caught client-side with a message naming the character.
  const origNotes = fieldOf(page, 'nt-' + kid).value;
  before = sent.length;
  fieldOf(page, 'nt-' + kid).value = 'wake\tnow';
  await formOf(page).dispatch('submit');
  out.tabError = (formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-error')[0] || {}).textContent || null;
  fieldOf(page, 'nt-' + kid).value = 'wake\u00a0now';
  await formOf(page).dispatch('submit');
  out.nbspError = (formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-error')[0] || {}).textContent || null;
  out.forbiddenCharSent = sent.length - before;
  fieldOf(page, 'nt-' + kid).value = origNotes;
  // M4c: a refusal other than machine or notes (e.g. invalid folder path) toasts and leaves mc-/nt- errors empty.
  const origFolder = fieldOf(page, 'wd-' + kid).value;
  fieldOf(page, 'wd-' + kid).value = 'not-a-path';
  await formOf(page).dispatch('submit');
  await settle();
  const mcErrAfterFolder = formOf(page).all((e) => e.attributes.id === 'mc-' + kid + '-error')[0] || {};
  const ntErrAfterFolder = formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-error')[0] || {};
  out.folderRefusalToast = toastTexts(true).slice(-1)[0] || null;
  out.folderRefusalFieldErrors = [
    [mcErrAfterFolder.textContent || '', Boolean(mcErrAfterFolder.hidden)],
    [ntErrAfterFolder.textContent || '', Boolean(ntErrAfterFolder.hidden)],
  ];
  fieldOf(page, 'wd-' + kid).value = origFolder;
  fieldOf(page, 'mc-' + kid).value = 'tomasz-desk';
  before = sent.length;
  await formOf(page).dispatch('submit');
  await settle();
  out.machineOnlySent = sent.slice(before).map((s) => s[3]);
  page = await open(who.alex);
  fieldOf(page, 'nt-' + kid).value = '<b>wake</b> <img src=x onerror=alert(1)>';
  await formOf(page).dispatch('submit');
  await settle();
  page = await open(who.alex);
  const shown = block(page, 'Kestrel');
  const shownLine = shown.all((e) => e.attributes['data-machine-notes'] !== undefined)[0] || null;
  out.markupText = shownLine ? shownLine.textContent : null;
  out.markupElements = shown.all((e) => e.tagName === 'IMG' || e.tagName === 'B').length;
  out.markupLineStructure = lineInfo(shownLine);
  fieldOf(page, 'nt-' + kid).value = 'x'.repeat(1001);
  await formOf(page).dispatch('submit');
  await settle();
  out.tooLongError = (formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-error')[0] || {}).textContent || null;
  // Fixing notes and submitting an over-long machine clears the stale notes error and routes
  // the machine refusal under mc-.
  fieldOf(page, 'nt-' + kid).value = '<b>wake</b> <img src=x onerror=alert(1)>';
  fieldOf(page, 'mc-' + kid).value = 'm'.repeat(121);
  await formOf(page).dispatch('submit');
  await settle();
  const ntErr = formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-error')[0] || {};
  out.tooLongMachineError = (formOf(page).all((e) => e.attributes.id === 'mc-' + kid + '-error')[0] || {}).textContent || null;
  out.staleNotesErrorAfterMachine = [ntErr.textContent || '', Boolean(ntErr.hidden)];
  // S2f and S2j: back at the stored values after a machine refusal, Save sends nothing,
  // clears BOTH mc- and nt- errors, and shows 'Nothing changed'.
  fieldOf(page, 'mc-' + kid).value = 'tomasz-desk';
  before = sent.length;
  await formOf(page).dispatch('submit');
  out.backToStoredToast = toastTexts().slice(-1)[0] || null;
  await settle();
  const mcErrBack = formOf(page).all((e) => e.attributes.id === 'mc-' + kid + '-error')[0] || {};
  const ntErrBack = formOf(page).all((e) => e.attributes.id === 'nt-' + kid + '-error')[0] || {};
  out.backToStoredSent = sent.length - before;
  out.backToStoredErrors = [
    [mcErrBack.textContent || '', Boolean(mcErrBack.hidden)],
    [ntErrBack.textContent || '', Boolean(ntErrBack.hidden)],
  ];
  const admin = await open(who.admin);
  await admin.all((e) => e.attributes['data-mine-choice'] === 'All')[0].dispatch('click');
  await settle();
  const adminKestrel = block(admin, 'Kestrel');
  out.adminMachineNotes = adminKestrel ? [adminKestrel.textContent.includes('tomasz-desk'), adminKestrel.textContent.includes('<b>wake</b>')] : null;
  out.adminMachineFields = adminKestrel ? adminKestrel.all((e) => e.attributes.id && /^(mc|nt)-/.test(e.attributes.id)).length : null;
  const adminFolderDetails = adminKestrel ? detailsOf(admin, 'Kestrel', 'wd-' + kid) : null;
  out.adminFolderSummary = adminFolderDetails ? adminFolderDetails.all((e) => e.tagName === 'SUMMARY')[0].textContent : null;
  // Clearing one field at a time on the real server renders only the remaining field; clearing
  // both renders no line at all.
  page = await open(who.alex);
  fieldOf(page, 'mc-' + kid).value = '';
  await formOf(page).dispatch('submit');
  await settle();
  page = await open(who.alex);
  out.notesOnlyLine = lineInfo(block(page, 'Kestrel').all((e) => e.attributes['data-machine-notes'] !== undefined)[0] || null);
  fieldOf(page, 'mc-' + kid).value = 'tomasz-desk';
  fieldOf(page, 'nt-' + kid).value = '';
  await formOf(page).dispatch('submit');
  await settle();
  page = await open(who.alex);
  out.machineOnlyLine = lineInfo(block(page, 'Kestrel').all((e) => e.attributes['data-machine-notes'] !== undefined)[0] || null);
  fieldOf(page, 'mc-' + kid).value = '';
  await formOf(page).dispatch('submit');
  await settle();
  page = await open(who.alex);
  out.bothClearedLine = lineInfo(block(page, 'Kestrel').all((e) => e.attributes['data-machine-notes'] !== undefined)[0] || null);
  // Direct unit checks for empty, non-string (C2), and RTL-override bidi isolation (C3).
  out.machineNotesEdge = typeof view.machineNotesLine === 'function' ? {
    bothNull: lineInfo(view.machineNotesLine({ id: 'a', machine: null, notes: null })),
    bothMissing: lineInfo(view.machineNotesLine({ id: 'a' })),
    bothEmpty: lineInfo(view.machineNotesLine({ id: 'a', machine: '', notes: '' })),
    bothSpaces: lineInfo(view.machineNotesLine({ id: 'a', machine: '   ', notes: ' ' })),
    nonStringsZero: lineInfo(view.machineNotesLine({ id: 'a', machine: 0, notes: 0 })),
    nonStringsArray: lineInfo(view.machineNotesLine({ id: 'a', machine: [], notes: ['box', '2'] })),
    nonStringsNumber: lineInfo(view.machineNotesLine({ id: 'a', machine: 42, notes: 99 })),
    machineOnly: lineInfo(view.machineNotesLine({ id: 'a', machine: 'box-1', notes: '' })),
    notesOnly: lineInfo(view.machineNotesLine({ id: 'a', machine: null, notes: 'ping me' })),
    bidi: lineInfo(view.machineNotesLine({ id: 'a', machine: '\u202erev', notes: 'real note' })),
    bidiPdi: lineInfo(view.machineNotesLine({ id: 'a', machine: '\u2069\u202eabc', notes: 'real note' })),
    invisibleOnly: lineInfo(view.machineNotesLine({ id: 'a', machine: '\u200b\u2060', notes: '\u00ad\u200e' })),
  } : 'not-exported';
}
out.sent = sent;
// ASCII only: the page's text has typographic quotes, and a Windows pipe is not UTF-8.
console.log(JSON.stringify(out).replace(/[^\x00-\x7f]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0')));
