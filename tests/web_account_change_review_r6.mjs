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
const clearDialogs = () => { for (const dialog of dialogs()) dialog.remove(); };
const fill = (form, values) => {
  for (const [id, value] of Object.entries(values)) form.querySelector('#' + id).value = value;
};
const dispositionControls = (node) => node.all((element) => element.tagName === 'INPUT'
  && ['checkbox', 'radio'].includes(element.attributes.type));

async function waitFor(test, message) {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    const value = test();
    if (value) return value;
    await pause();
  }
  throw new Error(message);
}

async function dialogFor(work) {
  const dialog = await waitFor(() => dialogs().at(-1), 'Expected a confirmation dialog');
  return { dialog, work };
}

async function answer({ dialog, work }, label) {
  const control = button(dialog, label);
  assert(control, `Missing ${label} button`);
  await control.dispatch('click');
  await work;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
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

const impact = {
  id: 'usr_alex',
  preview: true,
  revoke_agent_credentials_on_account_change: false,
  agent_credentials: [
    { agent_id: 'agt_kestrel', agent_name: 'Kestrel', credential_id: 'cred_keep', disposition: 'keep' },
  ],
};

function policyContext(read) {
  const office = makePolicy('office', true);
  const home = makePolicy('home', false);
  let reads = 0;
  const calls = [];
  return {
    calls,
    home,
    me: { id: 'usr_root', username: 'root', superuser: true },
    href: (p) => '#' + p,
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      agentCredentialPolicy: async () => {
        reads += 1;
        return reads === 1 ? { policy: office } : read.promise;
      },
      issueReset: async (...args) => {
        calls.push(args);
        return { reset_value: 'synthetic-reset-secret', revoke_agent_credentials_on_account_change: args[1] };
      },
      updateAgentCredentialPolicy: async () => ({ policy: home }),
    },
  };
}

async function saveHomeAndResolveRead(failure) {
  const read = deferred();
  const ctx = policyContext(read);
  const page = await admin.users(ctx);
  const panel = await waitFor(() => page.all((element) => element.attributes['aria-labelledby'] === 'agent-policy-heading')[0],
    'Expected policy panel');
  await waitFor(() => panel.querySelector('form'), 'Expected the immediate policy-panel read');
  panel.querySelector('#agent-policy-profile').value = 'home';
  panel.querySelector('#agent-policy-reason').value = 'Switch to Home keep';
  await panel.querySelector('form').dispatch('submit');
  if (failure) read.reject(new Error('late policy read failed'));
  else read.resolve({ policy: makePolicy('office', true) });
  await pause();
  await pause();
  const pending = await dialogFor(button(page, 'Reset password').dispatch('click'));
  assert(pending.dialog.textContent.includes('Home policy permits keeping'));
  const toggle = dispositionControls(pending.dialog)[0];
  assert(toggle, 'The newer Home keep save must survive the older policy read');
  assert.equal(Boolean(toggle.checked), false);
  await answer(pending, 'Issue reset code');
  assert.deepEqual(ctx.calls.at(-1), ['usr_alex', false]);
  assert.equal(panel.querySelector('#agent-policy-profile').value, 'home');
  clearDialogs();
}

await saveHomeAndResolveRead(false);
await saveHomeAndResolveRead(true);

function redeemContext() {
  const calls = [];
  return {
    calls,
    me: null,
    options: {},
    root: document.createElement('div'),
    api: {
      redeemReset: async (...args) => {
        calls.push(args);
        if (args[3] === true) return impact;
        if (calls.filter((call) => call[3] !== true).length === 1) throw { status: 429, message: 'Wait' };
        return { id: 'usr_alex', password_set: true };
      },
    },
  };
}

function fillRedeem(ctx) {
  const page = auth.redeem(ctx);
  ctx.root.replaceChildren(page);
  const form = page.querySelector('form');
  fill(form, { account: 'alex', code: 'original-code', new_password: 'new-password', confirm_password: 'new-password' });
  return form;
}

{
  const ctx = redeemContext();
  const form = fillRedeem(ctx);
  const first = await dialogFor(form.dispatch('submit'));
  await answer(first, 'Set password');
  form.querySelector('#code').value = 'replacement-code';
  const replacement = await dialogFor(form.dispatch('submit'));
  await answer(replacement, 'Cancel');
  form.querySelector('#code').value = 'original-code';
  const restored = await dialogFor(form.dispatch('submit'));
  assert.equal(ctx.calls.length, 4);
  assert.equal(ctx.calls[3][3], true, 'A cancelled replacement preview must expire the old confirmation');
  await answer(restored, 'Cancel');
  clearDialogs();
}

function accountContext() {
  const calls = [];
  return {
    calls,
    me: { id: 'usr_alex', username: 'alex', superuser: false, password_min_length: 1 },
    api: {
      changePassword: async (...args) => {
        calls.push(args);
        if (args[3] === true) return impact;
        if (calls.filter((call) => call[3] !== true).length === 1) throw { status: 429, message: 'Wait' };
        return { id: 'usr_alex', changed: true };
      },
    },
  };
}

{
  const ctx = accountContext();
  const page = await admin.account(ctx);
  const form = page.querySelector('form');
  fill(form, { current: 'old-password', next: 'new-password', confirm: 'new-password' });
  const first = await dialogFor(form.dispatch('submit'));
  await answer(first, 'Change password');
  form.querySelector('#next').value = 'replacement-password';
  form.querySelector('#confirm').value = 'replacement-password';
  const replacement = await dialogFor(form.dispatch('submit'));
  await answer(replacement, 'Cancel');
  fill(form, { next: 'new-password', confirm: 'new-password' });
  const restored = await dialogFor(form.dispatch('submit'));
  assert.equal(ctx.calls.length, 4);
  assert.equal(ctx.calls[3][3], true, 'A cancelled replacement preview must expire the old password confirmation');
  await answer(restored, 'Cancel');
  clearDialogs();
}

{
  const ctx = redeemContext();
  ctx.api.redeemReset = async (...args) => {
    ctx.calls.push(args);
    return { id: 'usr_alex', password_set: true };
  };
  const form = fillRedeem(ctx);
  await form.dispatch('submit');
  assert.equal(ctx.calls.length, 1);
  assert.equal(ctx.calls[0][3], true);
  assert(ctx.root.textContent.includes('Set a new password'));
  assert.equal(form.querySelector('#code').value, 'original-code');
  assert.equal(dialogs().length, 0);
}

{
  const ctx = accountContext();
  ctx.api.changePassword = async (...args) => {
    ctx.calls.push(args);
    return { id: 'usr_alex', changed: true };
  };
  const page = await admin.account(ctx);
  const form = page.querySelector('form');
  fill(form, { current: 'old-password', next: 'new-password', confirm: 'new-password' });
  await form.dispatch('submit');
  assert.equal(ctx.calls.length, 1);
  assert.equal(ctx.calls[0][3], true);
  assert.equal(form.querySelector('#next').value, 'new-password');
  assert.equal(form.querySelector('#confirm').value, 'new-password');
  assert(!page.querySelector('#account-status').textContent.includes('Password changed'));
  assert.equal(dialogs().length, 0);
}

console.log(JSON.stringify({ ok: true, checks: 'policy order, confirmation lifetime, preview markers' }));
