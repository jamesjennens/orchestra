import assert from 'node:assert/strict';

const supplied = process.argv.slice(2);
const shimUrl = supplied[0] || new URL('./web_dom_shim.mjs', import.meta.url).href;
const adminUrl = supplied[1] || new URL('../web/js/views/admin.js', import.meta.url).href;
const authUrl = supplied[2] || new URL('../web/js/views/auth.js', import.meta.url).href;
const { Element } = await import(shimUrl);
Element.prototype.showModal = function () { this.open = true; };
Element.prototype.close = function () { this.open = false; };
globalThis.window = globalThis.window || { isSecureContext: false };
const admin = await import(adminUrl);
const auth = await import(authUrl);

const pause = () => new Promise((resolve) => setTimeout(resolve, 0));
const buttons = (node) => node.all((element) => element.tagName === 'BUTTON');
const button = (node, label) => buttons(node).find((element) => element.textContent === label);
const dialogs = () => document.body.all((element) => element.tagName === 'DIALOG');
async function waitFor(test, message) {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    const value = test();
    if (value) return value;
    await pause();
  }
  throw new Error(message);
}
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function clearDialogs() { for (const dialog of dialogs()) dialog.remove(); }
function fill(form, values) {
  for (const [id, value] of Object.entries(values)) form.querySelector('#' + id).value = value;
}
function makePolicy(profile, revoke) {
  return {
    profile,
    source: 'stored',
    agent_credential_days: profile === 'office' ? 30 : 365,
    agent_credential_warning_days: 7,
    agent_credential_urgent_days: 0,
    agent_credential_extend_all: profile === 'home',
    revoke_agent_credentials_on_account_change: revoke,
  };
}
function policyPage(api) {
  return {
    me: { id: 'usr_root', username: 'root', superuser: true },
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      ...api,
    },
  };
}
function policyPanel(page) {
  return page.all((element) => element.attributes['aria-labelledby'] === 'agent-policy-heading')[0];
}
function assertPolicyEditor(page, profile) {
  const panel = policyPanel(page);
  assert.equal(panel.hidden, false);
  const selector = panel.querySelector('#agent-policy-profile');
  assert(selector, 'Expected the accepted policy editor to remain visible');
  assert.equal(selector.value, profile);
  assert.equal(panel.querySelector('input[name=agent_credential_days]').value, profile === 'home' ? '365' : '30');
}
function newAccountForm(page) {
  return page.querySelector('#u-username').parentNode.parentNode.parentNode;
}
const impact = {
  id: 'usr_alex', preview: true, revoke_agent_credentials_on_account_change: true,
  agent_credentials: [],
};
const only = process.env.R9_ONLY || '';
const selected = (name) => !only || only === name;

if (selected('policy-row-then-panel-failure')) {
  const panelRead = deferred();
  const home = makePolicy('home', false);
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      return reads === 1 ? panelRead.promise : { policy: home };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('#agent-policy-profile'), 'Expected the row policy editor');
  assertPolicyEditor(users, 'home');
  const error = new Error('synthetic late panel failure');
  error.status = 500;
  panelRead.reject(error);
  await pause();
  await pause();
  assertPolicyEditor(users, 'home');
  clearDialogs();
}

if (selected('policy-save-then-read-failure')) {
  const office = makePolicy('office', true);
  const home = makePolicy('home', false);
  const panelRead = deferred();
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      return reads === 1 ? panelRead.promise : { policy: office };
    },
    updateAgentCredentialPolicy: async () => ({ policy: home }),
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('form'), 'Expected initial row policy editor');
  policyPanel(users).querySelector('#agent-policy-profile').value = 'home';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'Save Home before a failed read';
  await policyPanel(users).querySelector('form').dispatch('submit');
  assertPolicyEditor(users, 'home');
  const error = new Error('synthetic post-save panel failure');
  error.status = 500;
  panelRead.reject(error);
  await pause();
  await pause();
  assertPolicyEditor(users, 'home');
  clearDialogs();
}

if (selected('disable-preview-policy-change')) {
  const preview = deferred();
  const home = makePolicy('home', false);
  const office = makePolicy('office', true);
  const calls = [];
  const keepImpact = {
    id: 'usr_alex', preview: true, revoke_agent_credentials_on_account_change: false,
    agent_credentials: [{ agent_name: 'Worker', agent_id: 'agt_worker', credential_id: 'cred_one', disposition: 'keep' }],
  };
  const context = policyPage({
    agentCredentialPolicy: async () => ({ policy: home }),
    updateAgentCredentialPolicy: async () => ({ policy: office }),
    disableAccount: async (...args) => {
      calls.push(args);
      if (args[1] === true && calls.length === 1) return preview.promise;
      if (args[1] === true) return impact;
      return { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('form'), 'Expected initial policy editor');
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const stale = button(users, 'Disable').dispatch('click');
  await waitFor(() => calls.length === 1, 'Expected disable preview');
  policyPanel(users).querySelector('#agent-policy-profile').value = 'office';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'Change policy during disable preview';
  await policyPanel(users).querySelector('form').dispatch('submit');
  preview.resolve(keepImpact);
  await pause();
  await pause();
  assert.equal(dialogs().length, 0, 'A stale disable preview must not ask for consent');
  await stale;
  assert.equal(calls.length, 1);
  const fresh = button(users, 'Disable').dispatch('click');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected a fresh disable preview dialog');
  assert(!dialog.textContent.includes('keep; unusable'));
  await button(dialog, 'Cancel').dispatch('click');
  await fresh;
  assert.equal(calls.length, 2);
  assert.equal(calls[1][1], true);
  clearDialogs();
}

if (selected('disable-confirm-policy-change')) {
  const home = makePolicy('home', false);
  const office = makePolicy('office', true);
  const calls = [];
  const keepImpact = {
    id: 'usr_alex', preview: true, revoke_agent_credentials_on_account_change: false,
    agent_credentials: [{ agent_name: 'Worker', agent_id: 'agt_worker', credential_id: 'cred_one', disposition: 'keep' }],
  };
  const context = policyPage({
    agentCredentialPolicy: async () => ({ policy: home }),
    updateAgentCredentialPolicy: async () => ({ policy: office }),
    disableAccount: async (...args) => {
      calls.push(args);
      if (args[1] === true) return keepImpact;
      return { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('form'), 'Expected initial policy editor');
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const stale = button(users, 'Disable').dispatch('click');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected disable confirmation');
  assert(dialog.textContent.includes('keep; unusable'));
  policyPanel(users).querySelector('#agent-policy-profile').value = 'office';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'Change policy during disable confirmation';
  await policyPanel(users).querySelector('form').dispatch('submit');
  await button(dialog, 'Disable account').dispatch('click');
  await stale;
  assert.equal(calls.length, 1, 'A policy change during confirmation must prevent the final request');
  assert.equal(calls[0][1], true);
  const fresh = button(users, 'Disable').dispatch('click');
  const freshDialog = await waitFor(() => dialogs().at(-1), 'Expected a fresh confirmation');
  await button(freshDialog, 'Cancel').dispatch('click');
  await fresh;
  assert.equal(calls.length, 2);
  assert.equal(calls[1][1], true);
  clearDialogs();
}

if (selected('policy-save-epoch')) {
  const office = makePolicy('office', true);
  const home = makePolicy('home', false);
  const rowRead = deferred();
  const save = deferred();
  let reads = 0;
  let updates = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      return reads <= 2 ? { policy: office } : rowRead.promise;
    },
    updateAgentCredentialPolicy: async () => { updates += 1; return save.promise; },
    createAccount: async () => ({ id: 'usr_new' }),
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('form'), 'Expected initial policy editor');
  policyPanel(users).querySelector('#agent-policy-profile').value = 'home';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'Pending save';
  fill(newAccountForm(users), { 'u-username': 'new-user', 'u-name': 'New User' });
  const refreshing = newAccountForm(users).dispatch('submit');
  await waitFor(() => reads === 3, 'Expected row read before save completion');
  const submitting = policyPanel(users).querySelector('form').dispatch('submit');
  await waitFor(() => updates === 1, 'Expected the policy save to start');
  rowRead.resolve({ policy: home });
  await refreshing;
  await pause();
  assertPolicyEditor(users, 'home');
  save.resolve({ policy: office });
  await submitting;
  assertPolicyEditor(users, 'office');
  clearDialogs();
}

if (selected('policy-save-order')) {
  const office = makePolicy('office', true);
  const home = makePolicy('home', false);
  const firstSave = deferred();
  const secondSave = deferred();
  const changes = [];
  const context = policyPage({
    agentCredentialPolicy: async () => ({ policy: office }),
    updateAgentCredentialPolicy: async (change) => {
      changes.push(change);
      return changes.length === 1 ? firstSave.promise : secondSave.promise;
    },
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('form'), 'Expected initial policy editor');
  policyPanel(users).querySelector('#agent-policy-profile').value = 'home';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'First queued save';
  const first = policyPanel(users).querySelector('form').dispatch('submit');
  await waitFor(() => changes.length === 1, 'Expected first save');
  policyPanel(users).querySelector('#agent-policy-profile').value = 'office';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'Second queued save';
  const second = policyPanel(users).querySelector('form').dispatch('submit');
  await pause();
  assert.equal(changes.length, 1, 'Policy saves must be serialized');
  firstSave.resolve({ policy: home });
  await waitFor(() => changes.length === 2, 'Expected second save after first completion');
  secondSave.resolve({ policy: office });
  await first;
  await second;
  assert.deepEqual(changes.map((change) => change.profile), ['home', 'office']);
  assertPolicyEditor(users, 'office');
  clearDialogs();
}

if (selected('redemption-preview-edit-restore')) {
  const preview = deferred();
  const calls = [];
  const context = {
    me: null,
    options: {},
    root: document.createElement('div'),
    api: {
      redeemReset: async (...args) => {
        calls.push(args);
        if (args[3] === true) return preview.promise;
        return { id: 'usr_alex', password_set: true };
      },
    },
  };
  const page = auth.redeem(context);
  context.root.replaceChildren(page);
  const form = page.querySelector('form');
  fill(form, { account: 'alex', code: 'original-code', new_password: 'new-password', confirm_password: 'new-password' });
  const pending = form.dispatch('submit');
  await waitFor(() => calls.length === 1, 'Expected redemption preview');
  form.querySelector('#code').value = 'edited-code';
  await form.querySelector('#code').dispatch('input');
  form.querySelector('#code').value = 'original-code';
  await form.querySelector('#code').dispatch('input');
  preview.resolve(impact);
  await pause();
  await pause();
  assert.equal(dialogs().length, 0, 'Edit-restore during preview must drop consent');
  await pending;
  assert.equal(calls.length, 1);
  clearDialogs();
}

const disableRetryMessage = 'The account disable preview is out of date. The account has not been disabled. Choose Disable again.';
function assertDisableRetry(page) {
  const status = page.all((element) => element.attributes.role === 'alert')[0];
  assert(status, 'Expected the disable status alert');
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, disableRetryMessage);
}
async function refreshThroughRow(page) {
  fill(newAccountForm(page), { 'u-username': 'new-user', 'u-name': 'New User' });
  await newAccountForm(page).dispatch('submit');
}

if (selected('disable-preview-row-policy-change')) {
  const preview = deferred();
  const home = makePolicy('home', false);
  const office = makePolicy('office', true);
  const calls = [];
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      return { policy: reads <= 2 ? home : office };
    },
    createAccount: async () => ({ id: 'usr_new' }),
    disableAccount: async (...args) => {
      calls.push(args);
      return args[1] === true ? preview.promise : { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const stale = button(users, 'Disable').dispatch('click');
  await waitFor(() => calls.length === 1, 'Expected disable preview');
  await refreshThroughRow(users);
  await waitFor(() => reads === 3, 'Expected another admin policy through the row read');
  preview.resolve(impact);
  await stale;
  assert.equal(calls.length, 1);
  assert.equal(dialogs().length, 0, 'A stale row-read preview must not ask for consent');
  assertDisableRetry(users);
  clearDialogs();
}

if (selected('disable-confirm-row-policy-change')) {
  const home = makePolicy('home', false);
  const office = makePolicy('office', true);
  const calls = [];
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      return { policy: reads <= 2 ? home : office };
    },
    createAccount: async () => ({ id: 'usr_new' }),
    disableAccount: async (...args) => {
      calls.push(args);
      return args[1] === true ? impact : { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const stale = button(users, 'Disable').dispatch('click');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected disable confirmation');
  await refreshThroughRow(users);
  await waitFor(() => reads === 3, 'Expected another admin policy through the row read');
  await button(dialog, 'Disable account').dispatch('click');
  await stale;
  assert.equal(calls.length, 1, 'A row-read policy change must prevent the final request');
  assertDisableRetry(users);
  clearDialogs();
}

if (selected('disable-preview-same-policy-row-read')) {
  const preview = deferred();
  const home = makePolicy('home', false);
  const calls = [];
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => { reads += 1; return { policy: home }; },
    createAccount: async () => ({ id: 'usr_new' }),
    disableAccount: async (...args) => {
      calls.push(args);
      return args[1] === true ? preview.promise : { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const pending = button(users, 'Disable').dispatch('click');
  await waitFor(() => calls.length === 1, 'Expected disable preview');
  await refreshThroughRow(users);
  await waitFor(() => reads === 3, 'Expected same-policy row read during preview');
  preview.resolve(impact);
  const dialog = await waitFor(() => dialogs().at(-1), 'Same policy must keep the preview valid');
  await button(dialog, 'Disable account').dispatch('click');
  await pending;
  assert.equal(calls.length, 2);
  assert.equal(calls[0][1], true);
  assert.equal(calls[1][1], undefined);
  clearDialogs();
}

if (selected('disable-confirm-same-policy-row-read')) {
  const home = makePolicy('home', false);
  const calls = [];
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => { reads += 1; return { policy: home }; },
    createAccount: async () => ({ id: 'usr_new' }),
    disableAccount: async (...args) => {
      calls.push(args);
      return args[1] === true ? impact : { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const pending = button(users, 'Disable').dispatch('click');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected disable confirmation');
  await refreshThroughRow(users);
  await waitFor(() => reads === 3, 'Expected same-policy row read during confirmation');
  await button(dialog, 'Disable account').dispatch('click');
  await pending;
  assert.equal(calls.length, 2, 'Same policy must keep open confirmation valid');
  assert.equal(calls[0][1], true);
  assert.equal(calls[1][1], undefined);
  clearDialogs();
}

if (selected('consecutive-disable-same-policy-row-read')) {
  const secondRead = deferred();
  const secondPreview = deferred();
  const home = makePolicy('home', false);
  const calls = [];
  let reads = 0;
  let previews = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      return reads === 3 ? secondRead.promise : { policy: home };
    },
    disableAccount: async (...args) => {
      calls.push(args);
      if (args[1] === true) {
        previews += 1;
        return previews === 2 ? secondPreview.promise : impact;
      }
      return { id: 'usr_alex', disabled: true };
    },
  });
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Disable'), 'Expected first disable button');
  const first = button(users, 'Disable').dispatch('click');
  const firstDialog = await waitFor(() => dialogs().at(-1), 'Expected first confirmation');
  await button(firstDialog, 'Disable account').dispatch('click');
  await first;
  await waitFor(() => reads === 3, 'Expected the post-disable row read');
  const second = button(users, 'Disable').dispatch('click');
  await waitFor(() => previews === 2, 'Expected second consecutive preview');
  secondRead.resolve({ policy: home });
  await pause();
  secondPreview.resolve(impact);
  const secondDialog = await waitFor(() => dialogs().at(-1), 'Same policy must allow the second confirmation');
  await button(secondDialog, 'Disable account').dispatch('click');
  await second;
  assert.deepEqual(calls.map((args) => args[1]), [true, undefined, true, undefined]);
  clearDialogs();
}

if (selected('policy-all-reads-fail-then-retry')) {
  const home = makePolicy('home', false);
  const retryRead = deferred();
  let reads = 0;
  const context = policyPage({
    agentCredentialPolicy: async () => {
      reads += 1;
      if (reads <= 2) throw Object.assign(new Error('synthetic policy read failure'), { status: 503 });
      return retryRead.promise;
    },
  });
  const users = await admin.users(context);
  await waitFor(() => reads === 2, 'Expected both initial policy reads to fail');
  await pause();
  const panel = policyPanel(users);
  assert.equal(panel.hidden, false);
  assert(panel.textContent.includes('Could not load'));
  const retrying = button(panel, 'Try again').dispatch('click');
  await waitFor(() => reads === 3, 'Expected the retry read');
  retryRead.resolve({ policy: home });
  await retrying;
  assertPolicyEditor(users, 'home');
  clearDialogs();
}

if (selected('disable-invalid-preview-after-policy-change')) {
  const preview = deferred();
  const home = makePolicy('home', false);
  const office = makePolicy('office', true);
  const calls = [];
  const context = policyPage({
    agentCredentialPolicy: async () => ({ policy: home }),
    updateAgentCredentialPolicy: async () => ({ policy: office }),
    disableAccount: async (...args) => {
      calls.push(args);
      return preview.promise;
    },
  });
  const users = await admin.users(context);
  await waitFor(() => policyPanel(users).querySelector('form'), 'Expected initial policy editor');
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  const pending = button(users, 'Disable').dispatch('click');
  await waitFor(() => calls.length === 1, 'Expected disable preview');
  policyPanel(users).querySelector('#agent-policy-profile').value = 'office';
  policyPanel(users).querySelector('#agent-policy-reason').value = 'Change policy before an invalid preview';
  await policyPanel(users).querySelector('form').dispatch('submit');
  preview.resolve(null);
  await pending;
  assert.equal(calls.length, 1);
  assert.equal(dialogs().length, 0);
  const status = users.all((element) => element.attributes.role === 'alert')[0];
  assert(status, 'Expected the disable status alert');
  assert.equal(status.hidden, false);
  assert.equal(status.textContent,
    'The account disable preview response was not valid. The account has not been disabled.');
  clearDialogs();
}

console.log(JSON.stringify({ ok: true, checks: 'r9 policy failures, revisions and consent pins' }));
