import assert from 'node:assert/strict';

const supplied = process.argv.slice(2);
const shimUrl = supplied[0] || new URL('./web_dom_shim.mjs', import.meta.url).href;
const adminUrl = supplied[1] || new URL('../web/js/views/admin.js', import.meta.url).href;
const { Element } = await import(shimUrl);
Element.prototype.showModal = function () { this.open = true; };
Element.prototype.close = function () { this.open = false; };
globalThis.window = globalThis.window || { isSecureContext: false };
const admin = await import(adminUrl);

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

console.log(JSON.stringify({ ok: true, checks: 'failed policy read says and sends revocation' }));
