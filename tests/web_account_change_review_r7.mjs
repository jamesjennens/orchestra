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

const only = process.env.R7_ONLY || '';
const selected = (name) => !only || only === name;

if (selected('fallback')) {
  const calls = [];
  const ctx = {
    me: { id: 'usr_root', username: 'root', superuser: true },
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      agentCredentialPolicy: async () => {
        const error = new Error('synthetic policy read failure');
        error.status = 500;
        throw error;
      },
      issueReset: async (...args) => {
        calls.push(args);
        return { reset_value: 'synthetic-reset-secret', revoke_agent_credentials_on_account_change: args[1] };
      },
    },
  };
  const page = await admin.users(ctx);
  const reset = await waitFor(() => button(page, 'Reset password'), 'Expected the reset button');
  const work = reset.dispatch('click');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected a reset confirmation dialog');
  assert(dialog.textContent.includes('Agent credentials will be revoked when this reset is used.'));
  assert(!dialog.textContent.includes('The installation policy determines whether'));
  assert.equal(dialog.all((element) => element.tagName === 'INPUT'
    && ['checkbox', 'radio'].includes(element.attributes.type)).length, 0);
  await button(dialog, 'Issue reset code').dispatch('click');
  await work;
  assert.deepEqual(calls, [['usr_alex', true]]);
}

function clearDialogs() { for (const dialog of dialogs()) dialog.remove(); }
function fill(form, values) {
  for (const [id, value] of Object.entries(values)) form.querySelector('#' + id).value = value;
}
function dispositionControls(node) {
  return node.all((element) => element.tagName === 'INPUT'
    && ['checkbox', 'radio'].includes(element.attributes.type));
}
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
async function dialogFor(work) {
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected a confirmation dialog');
  return { dialog, work };
}
async function answer({ dialog, work }, label) {
  await button(dialog, label).dispatch('click');
  await work;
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
clearDialogs();

if (selected('policy-refresh')) {
  const office = makePolicy('office', true);
  const home = makePolicy('home', false);
  const issued = [];
  const created = [];
  let reads = 0;
  let failReads = false;
  let failSave = false;
  const context = {
    me: { id: 'usr_root', username: 'root', superuser: true },
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      agentCredentialPolicy: async () => {
        reads += 1;
        if (failReads) throw new Error('synthetic refresh failure');
        return { policy: office };
      },
      updateAgentCredentialPolicy: async () => {
        if (failSave) throw new Error('synthetic later save failure');
        return { policy: home };
      },
      createAccount: async (...args) => { created.push(args); return { id: 'usr_new' }; },
      issueReset: async (...args) => {
        issued.push(args);
        return { reset_value: 'synthetic-reset-secret', revoke_agent_credentials_on_account_change: args[1] };
      },
    },
  };
  const users = await admin.users(context);
  const panel = await waitFor(() => users.all((element) => element.attributes['aria-labelledby'] === 'agent-policy-heading')[0],
    'Expected policy panel');
  await waitFor(() => panel.querySelector('form'), 'Expected policy form');
  panel.querySelector('#agent-policy-reason').value = 'Save Home keep';
  await panel.querySelector('form').dispatch('submit');
  failSave = true;
  panel.querySelector('#agent-policy-reason').value = 'Fail a later save';
  await panel.querySelector('form').dispatch('submit');
  failReads = true;
  const createForm = users.querySelector('#u-username').parentNode.parentNode.parentNode;
  fill(createForm, { 'u-username': 'new-user', 'u-name': 'New User' });
  const beforeRefresh = reads;
  await createForm.dispatch('submit');
  await waitFor(() => reads > beforeRefresh, 'Expected the post-create policy refresh');
  await pause();
  assert.equal(created.length, 1);
  const pending = await dialogFor(button(users, 'Reset password').dispatch('click'));
  assert(pending.dialog.textContent.includes('Home policy permits keeping'));
  const toggle = dispositionControls(pending.dialog)[0];
  assert(toggle, 'A failed save and row refresh must retain the known Home keep policy');
  assert.equal(Boolean(toggle.checked), false);
  await answer(pending, 'Issue reset code');
  assert.deepEqual(issued, [['usr_alex', false]]);
  clearDialogs();
}

if (selected('policy-late')) {
  const latePanel = deferred();
  const home = makePolicy('home', false);
  let reads = 0;
  const context = {
    me: { id: 'usr_root', username: 'root', superuser: true },
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      agentCredentialPolicy: async () => {
        reads += 1;
        return reads === 1 ? latePanel.promise : { policy: home };
      },
      issueReset: async () => ({ reset_value: 'unused' }),
    },
  };
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Reset password'), 'Expected account rows');
  const first = await dialogFor(button(users, 'Reset password').dispatch('click'));
  assert(first.dialog.textContent.includes('Home policy permits keeping'));
  await answer(first, 'Cancel');
  latePanel.resolve({ policy: makePolicy('office', true) });
  await pause();
  await pause();
  const afterLateRead = await dialogFor(button(users, 'Reset password').dispatch('click'));
  assert(afterLateRead.dialog.textContent.includes('Home policy permits keeping'),
    'A late panel read must not replace the newer row policy');
  assert.equal(dispositionControls(afterLateRead.dialog).length, 1);
  await answer(afterLateRead, 'Cancel');
  clearDialogs();
}

const impact = {
  id: 'usr_alex', preview: true, revoke_agent_credentials_on_account_change: true,
  agent_credentials: [],
};

if (selected('account-edit')) {
  const calls = [];
  let finals = 0;
  const context = {
    me: { id: 'usr_alex', username: 'alex', superuser: false, password_min_length: 1 },
    api: {
      changePassword: async (...args) => {
        calls.push(args);
        if (args[3] === true) return impact;
        finals += 1;
        if (finals === 1) throw { status: 429, message: 'Wait' };
        return { id: 'usr_alex', changed: true };
      },
    },
  };
  const account = await admin.account(context);
  const form = account.querySelector('form');
  fill(form, { current: 'old-password', next: 'new-password', confirm: 'new-password' });
  await answer(await dialogFor(form.dispatch('submit')), 'Change password');
  form.querySelector('#current').value = 'edited-password';
  await form.dispatch('input');
  form.querySelector('#current').value = 'old-password';
  await form.dispatch('input');
  const restored = await dialogFor(form.dispatch('submit'));
  assert.equal(calls.length, 3);
  assert.equal(calls[2][3], true, 'Edit-restore must expire confirmed password consent');
  await answer(restored, 'Cancel');
  clearDialogs();
}

if (selected('account-double')) {
  const last = deferred();
  const calls = [];
  let finals = 0;
  const context = {
    me: { id: 'usr_alex', username: 'alex', superuser: false, password_min_length: 1 },
    api: {
      changePassword: async (...args) => {
        calls.push(args);
        if (args[3] === true) return impact;
        finals += 1;
        return last.promise;
      },
    },
  };
  const account = await admin.account(context);
  const form = account.querySelector('form');
  fill(form, { current: 'old-password', next: 'new-password', confirm: 'new-password' });
  const pending = form.dispatch('submit');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected password confirmation');
  await button(dialog, 'Change password').dispatch('click');
  await waitFor(() => finals === 1, 'Expected the first final password change');
  const duplicate = form.dispatch('submit');
  await pause();
  assert.equal(finals, 1, 'A second submit must not start another final password change');
  last.resolve({ id: 'usr_alex', changed: true });
  await pending;
  await duplicate;
  assert.equal(calls.length, 2);
  clearDialogs();
}

function redemptionContext(finalRedeem) {
  const calls = [];
  const context = {
    calls,
    me: null,
    options: {},
    root: document.createElement('div'),
    api: {
      redeemReset: async (...args) => {
        calls.push(args);
        if (args[3] === true) return impact;
        return finalRedeem(args);
      },
    },
  };
  const page = auth.redeem(context);
  context.root.replaceChildren(page);
  const form = page.querySelector('form');
  fill(form, { account: 'alex', code: 'original-code', new_password: 'new-password', confirm_password: 'new-password' });
  return { context, form };
}

if (selected('redemption-edit')) {
  let finals = 0;
  const { context, form } = redemptionContext(async () => {
    finals += 1;
    if (finals === 1) throw { status: 429, message: 'Wait' };
    return { id: 'usr_alex', password_set: true };
  });
  await answer(await dialogFor(form.dispatch('submit')), 'Set password');
  form.querySelector('#code').value = 'edited-code';
  await form.dispatch('input');
  form.querySelector('#code').value = 'original-code';
  await form.dispatch('input');
  const restored = await dialogFor(form.dispatch('submit'));
  assert.equal(context.calls.length, 3);
  assert.equal(context.calls[2][3], true, 'Edit-restore must expire confirmed redemption consent');
  await answer(restored, 'Cancel');
  clearDialogs();
}

if (selected('redemption-double')) {
  const last = deferred();
  let finals = 0;
  const { context, form } = redemptionContext(() => {
    finals += 1;
    return last.promise;
  });
  const pending = form.dispatch('submit');
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected redemption confirmation');
  await button(dialog, 'Set password').dispatch('click');
  await waitFor(() => finals === 1, 'Expected the first final redemption');
  const duplicate = form.dispatch('submit');
  await pause();
  assert.equal(finals, 1, 'A second submit must not start another final redemption');
  last.resolve({ id: 'usr_alex', password_set: true });
  await pending;
  await duplicate;
  assert.equal(context.calls.length, 2);
  clearDialogs();
}

if (selected('empty-password')) for (const empty of [null, {}]) {
  const context = {
    me: { id: 'usr_alex', username: 'alex', superuser: false, password_min_length: 1 },
    api: { changePassword: async () => empty },
  };
  const account = await admin.account(context);
  const form = account.querySelector('form');
  fill(form, { current: 'old-password', next: 'new-password', confirm: 'new-password' });
  await form.dispatch('submit');
  assert.equal(form.querySelector('#account-status').hidden, false);
  assert(form.querySelector('#account-status').textContent.includes('preview response was not valid'));
  assert.equal(dialogs().length, 0);
}

if (selected('empty-redemption')) for (const empty of [null, {}]) {
  const { context, form } = redemptionContext(async () => empty);
  context.api.redeemReset = async () => empty;
  await form.dispatch('submit');
  const alerts = context.root.all((element) => element.attributes.role === 'alert');
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].hidden, false);
  assert(alerts[0].textContent.includes('preview response was not valid'));
  assert.equal(dialogs().length, 0);
}

if (selected('empty-disable')) for (const empty of [null, {}]) {
  const calls = [];
  const context = {
    me: { id: 'usr_root', username: 'root', superuser: true },
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      agentCredentialPolicy: async () => ({ policy: makePolicy('office', true) }),
      disableAccount: async (...args) => { calls.push(args); return empty; },
    },
  };
  const users = await admin.users(context);
  await waitFor(() => button(users, 'Disable'), 'Expected disable button');
  await button(users, 'Disable').dispatch('click');
  assert.equal(calls.length, 1);
  assert(users.textContent.includes('The account disable preview response was not valid. The account has not been disabled.'));
  assert.equal(dialogs().length, 0);
}

console.log(JSON.stringify({ ok: true, checks: 'r7 policy state, confirmation lifetime and preview feedback' }));
