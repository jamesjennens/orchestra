import assert from 'node:assert/strict';

const supplied = process.argv.slice(2);
const shimUrl = supplied[0] || new URL('./web_dom_shim.mjs', import.meta.url).href;
const apiUrl = (supplied.length === 4 ? supplied[1] : null) || new URL('../web/js/api.js', import.meta.url).href;
const adminUrl = (supplied.length === 4 ? supplied[2] : supplied[1]) || new URL('../web/js/views/admin.js', import.meta.url).href;
const authUrl = (supplied.length === 4 ? supplied[3] : supplied[2]) || new URL('../web/js/views/auth.js', import.meta.url).href;
const { Element } = await import(shimUrl);
Element.prototype.showModal = function () { this.open = true; };
Element.prototype.close = function () { this.open = false; };
globalThis.window = globalThis.window || { isSecureContext: false };
const { createApi } = await import(apiUrl);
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

const impact = {
  id: 'usr_alex',
  preview: true,
  revoke_agent_credentials_on_account_change: false,
  agent_credentials: [
    { agent_id: 'agt_kestrel', agent_name: 'Kestrel', credential_id: 'cred_keep', disposition: 'keep' },
    { agent_id: 'agt_falcon', agent_name: 'Falcon', credential_id: 'cred_revoke', disposition: 'revoke' },
  ],
};

// The JSON adapter adds only the requested optional fields.
{
  const sent = [];
  const api = createApi(async (method, path, headers, body) => {
    sent.push({ method, path, body: body === undefined ? null : JSON.parse(body) });
    return { status: 200, data: { id: 'ok' } };
  });
  await api.redeemReset('alex', 'code', 'new-password');
  await api.redeemReset('alex', 'code', 'new-password', true);
  await api.changePassword('usr_alex', 'old-password', 'new-password');
  await api.changePassword('usr_alex', 'old-password', 'new-password', true);
  await api.issueReset('usr_alex');
  await api.issueReset('usr_alex', false);
  await api.issueReset('usr_alex', true);
  await api.disableAccount('usr_alex');
  await api.disableAccount('usr_alex', true);
  assert.deepEqual(sent.map(({ path, body }) => ({ path, body })), [
    { path: '/v1/accounts/reset/redeem', body: { identifier: 'alex', reset_value: 'code', new_password: 'new-password' } },
    { path: '/v1/accounts/reset/redeem', body: { identifier: 'alex', reset_value: 'code', new_password: 'new-password', preview: true } },
    { path: '/v1/accounts/usr_alex/password', body: { current_password: 'old-password', new_password: 'new-password' } },
    { path: '/v1/accounts/usr_alex/password', body: { current_password: 'old-password', new_password: 'new-password', preview: true } },
    { path: '/v1/accounts/usr_alex/reset', body: {} },
    { path: '/v1/accounts/usr_alex/reset', body: { revoke_agent_credentials_on_account_change: false } },
    { path: '/v1/accounts/usr_alex/reset', body: { revoke_agent_credentials_on_account_change: true } },
    { path: '/v1/accounts/usr_alex/disable', body: {} },
    { path: '/v1/accounts/usr_alex/disable', body: { preview: true } },
  ]);
}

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
        return args[3] === true ? impact : { id: 'usr_alex', password_set: true };
      },
    },
  };
}

function fillRedeem(ctx) {
  const page = auth.redeem(ctx);
  const form = page.querySelector('form');
  fill(form, { account: 'alex', code: 'synthetic-code', new_password: 'new-password', confirm_password: 'new-password' });
  return form;
}

// A signed-out redeemer sees token-validated impact but cannot choose a disposition.
{
  const ctx = redeemContext();
  const form = fillRedeem(ctx);
  const pending = await dialogFor(form.dispatch('submit'));
  assert.equal(ctx.calls.length, 1);
  assert.equal(ctx.calls[0][3], true);
  assert.equal(dispositionControls(pending.dialog).length, 0);
  assert(pending.dialog.textContent.includes('Kestrel (agt_kestrel), credential cred_keep: keep'));
  assert(pending.dialog.textContent.includes('Falcon (agt_falcon), credential cred_revoke: revoke'));
  assert(!pending.dialog.textContent.includes('synthetic-code'));
  assert(!pending.dialog.textContent.includes('new-password'));
  await answer(pending, 'Cancel');
  assert.equal(ctx.calls.length, 1);
  clearDialogs();

  const accepted = await dialogFor(form.dispatch('submit'));
  await answer(accepted, 'Set password');
  assert.equal(ctx.calls.length, 3);
  assert.equal(ctx.calls[1][3], true);
  assert.equal(ctx.calls[2][3], undefined);
  assert(ctx.root.textContent.includes('Sign in'));
}

function accountContext() {
  const calls = [];
  return {
    calls,
    me: { id: 'usr_alex', username: 'alex', superuser: false, password_min_length: 1 },
    api: {
      changePassword: async (...args) => {
        calls.push(args);
        return args[3] === true ? impact : { id: 'usr_alex', changed: true };
      },
    },
  };
}

// Password change requires a second explicit action and offers no self-service override.
{
  const ctx = accountContext();
  const page = await admin.account(ctx);
  const form = page.querySelector('form');
  fill(form, { current: 'old-password', next: 'new-password', confirm: 'new-password' });
  const cancelled = await dialogFor(form.dispatch('submit'));
  assert.equal(ctx.calls.length, 1);
  assert.equal(ctx.calls[0][3], true);
  assert.equal(dispositionControls(cancelled.dialog).length, 0);
  assert(cancelled.dialog.textContent.includes('cred_keep'));
  await answer(cancelled, 'Cancel');
  assert.equal(ctx.calls.length, 1);
  assert(page.querySelector('#account-status').hidden);

  const accepted = await dialogFor(form.dispatch('submit'));
  await answer(accepted, 'Change password');
  assert.equal(ctx.calls.length, 3);
  assert.equal(ctx.calls[2][3], undefined);
  assert.equal(page.querySelector('#account-status').hidden, false);
  clearDialogs();
}

function usersContext(profile, revokeDefault = profile === 'office') {
  const policy = {
    profile,
    source: 'stored',
    agent_credential_days: profile === 'office' ? 30 : 365,
    agent_credential_warning_days: 7,
    agent_credential_urgent_days: 0,
    agent_credential_extend_all: profile === 'home',
    revoke_agent_credentials_on_account_change: revokeDefault,
  };
  const calls = [];
  return {
    calls,
    policy,
    me: { id: 'usr_root', username: 'root', superuser: true },
    api: {
      accounts: async () => ({ items: [{
        id: 'usr_alex', username: 'alex', display_name: 'Alex', disabled: false, superuser: false,
        projects_created: 0, projects_held: [], project_grant: null,
      }] }),
      agentCredentialPolicy: async () => ({ policy }),
      issueReset: async (...args) => {
        calls.push(['reset', ...args]);
        return { reset_value: 'synthetic-reset-secret',
          revoke_agent_credentials_on_account_change: args[1] === undefined ? policy.revoke_agent_credentials_on_account_change : args[1] };
      },
      disableAccount: async (...args) => {
        calls.push(['disable', ...args]);
        return args[1] === true ? impact : { id: 'usr_alex', disabled: true };
      },
      updateAgentCredentialPolicy: async (values) => {
        calls.push(['policy', values]);
        return { policy };
      },
    },
  };
}

async function usersPage(ctx) {
  const page = await admin.users(ctx);
  await waitFor(() => button(page, 'Reset password'), 'Expected the account rows to load');
  return page;
}

// Home alone offers the reset-time choice, defaulting to keep and allowing explicit revoke.
{
  const ctx = usersContext('home');
  const page = await usersPage(ctx);
  const kept = await dialogFor(button(page, 'Reset password').dispatch('click'));
  const toggle = dispositionControls(kept.dialog)[0];
  assert(toggle);
  assert.equal(Boolean(toggle.checked), false);
  await answer(kept, 'Issue reset code');
  assert.deepEqual(ctx.calls[0], ['reset', 'usr_alex', false]);
  assert(dialogs().at(-1).textContent.includes('Agent credentials will be kept'));
  clearDialogs();

  const revoked = await dialogFor(button(page, 'Reset password').dispatch('click'));
  dispositionControls(revoked.dialog)[0].checked = true;
  await answer(revoked, 'Issue reset code');
  assert.deepEqual(ctx.calls[1], ['reset', 'usr_alex', true]);
  clearDialogs();
}

// Home's revoke default still permits an explicit keep, and the checkbox starts checked.
{
  const ctx = usersContext('home', true);
  const page = await usersPage(ctx);
  const revoked = await dialogFor(button(page, 'Reset password').dispatch('click'));
  const toggle = dispositionControls(revoked.dialog)[0];
  assert(toggle);
  assert.equal(Boolean(toggle.checked), true);
  await answer(revoked, 'Issue reset code');
  assert.deepEqual(ctx.calls[0], ['reset', 'usr_alex', true]);
  clearDialogs();

  const kept = await dialogFor(button(page, 'Reset password').dispatch('click'));
  dispositionControls(kept.dialog)[0].checked = false;
  await answer(kept, 'Issue reset code');
  assert.deepEqual(ctx.calls[1], ['reset', 'usr_alex', false]);
  clearDialogs();
}

// Office has no reset untick, and its policy-panel revoke switch is always on and disabled.
{
  const ctx = usersContext('office');
  const page = await usersPage(ctx);
  const pending = await dialogFor(button(page, 'Reset password').dispatch('click'));
  assert.equal(dispositionControls(pending.dialog).length, 0);
  assert(pending.dialog.textContent.includes('Office policy always revokes'));
  await answer(pending, 'Cancel');
  assert.equal(ctx.calls.filter(([name]) => name === 'reset').length, 0);

  const panel = page.all((element) => element.attributes['aria-labelledby'] === 'agent-policy-heading')[0];
  const revoke = panel.all((element) => element.attributes.name === 'revoke_agent_credentials_on_account_change')[0];
  assert.equal(revoke.checked, true);
  assert.equal(revoke.disabled, true);
  panel.querySelector('#agent-policy-reason').value = 'Synthetic policy check';
  await panel.querySelector('form').dispatch('submit');
  const saved = ctx.calls.find(([name]) => name === 'policy');
  assert.equal(saved[1].revoke_agent_credentials_on_account_change, true);
  clearDialogs();
}

// Disable previews first; kept credentials are explicitly described as unusable.
{
  const ctx = usersContext('home');
  const page = await usersPage(ctx);
  const cancelled = await dialogFor(button(page, 'Disable').dispatch('click'));
  assert.deepEqual(ctx.calls, [['disable', 'usr_alex', true]]);
  assert(cancelled.dialog.textContent.includes('cred_keep: keep; unusable while the account is disabled'));
  assert(cancelled.dialog.textContent.includes('Kestrel (agt_kestrel)'));
  await answer(cancelled, 'Cancel');
  assert.equal(ctx.calls.length, 1);

  const accepted = await dialogFor(button(page, 'Disable').dispatch('click'));
  await answer(accepted, 'Disable account');
  assert.deepEqual(ctx.calls.slice(0, 3), [
    ['disable', 'usr_alex', true],
    ['disable', 'usr_alex', true],
    ['disable', 'usr_alex'],
  ]);
  clearDialogs();
}

console.log(JSON.stringify({ ok: true, checks: 'api defaults, redeem, password, Home reset both defaults, Office policy, disable' }));
