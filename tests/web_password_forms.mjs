// The two web places a password is set, run under Node with tests/web_dom_shim.mjs:
// web/js/views/admin.js `account` (change own password) and web/js/views/auth.js `redeem`
// (set a new password from a reset code). kittrial-5bb.363.
//
// argv: shim URL, admin.js URL, auth.js URL. Prints one JSON object of observations; the
// Python test asserts on it. The fake api records every call, so "sends nothing" is a
// counted fact, not an absence of a visible message.
import assert from 'node:assert/strict';

const [shimUrl, adminUrl, authUrl] = process.argv.slice(2);
const { Element } = await import(shimUrl);
Element.prototype.showModal = function () { this.open = true; };
Element.prototype.close = function () { this.open = false; };
globalThis.window = globalThis.window || { isSecureContext: false };
const admin = await import(adminUrl);
const auth = await import(authUrl);

const calls = [];
const PASSWORD_MISMATCH = 'The two new passwords do not match.';
const PASSWORD_WHITESPACE = 'A password cannot be only spaces.';

// A null minimum is the reset page signed out: there is no session answer to read.
function context(minimum) {
  return {
    me: minimum === null ? null : { id: 'usr_alex', username: 'alex', display_name: 'Alex',
      superuser: false, password_min_length: minimum },
    options: {},
    api: {
      changePassword: async (...args) => {
        calls.push(['change', ...args]);
        return args[3] === true ? { id: 'usr_alex', changed: true, preview: true } : { id: 'usr_alex', changed: true };
      },
      redeemReset: async (...args) => { calls.push(['redeem', ...args]); return { id: 'usr_alex', password_set: true }; },
    },
    root: document.createElement('div'),
    href: (path) => '#' + path,
    go() {},
  };
}

const formOf = (page) => page.querySelector('form');
const errorOf = (form, id) => {
  const error = form.querySelector('#' + id + '-error');
  return error && !error.hidden ? error.textContent : null;
};
const hintOf = (form, id) => {
  const hint = form.querySelector('#' + id + '-hint');
  return hint ? hint.textContent : null;
};
function fill(form, values) {
  for (const [id, value] of Object.entries(values)) form.querySelector('#' + id).value = value;
}

// -- the account page: change own password -------------------------------------
async function accountPage(minimum) {
  const before = calls.length;
  const ctx = context(minimum);
  const page = await admin.account(ctx);
  const form = formOf(page);
  return { page, form, ctx, before };
}

const out = {};

// -- the cursor: each form opens in its first empty field (kittrial-5bb.503) -------
// The views schedule the focus after the form is in the page, so each case waits one tick.
// These run first: a timer left by a form earlier in this script would fire inside a later case.
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (root, label) => root.all((e) => e.tagName === 'BUTTON' && e.textContent === label)[0];
async function submitAccount(form, answer) {
  const pending = form.dispatch('submit');
  await settle();
  const dialog = document.body.all((e) => e.tagName === 'DIALOG').at(-1);
  if (!dialog) throw new Error('Expected password-change confirmation');
  await button(dialog, answer).dispatch('click');
  await pending;
}
const focusedId = () => {
  const active = document.activeElement;
  return active && active !== document.body ? (active.attributes.id || null) : null;
};
const elementWithId = (id) => { const el = document.createElement('input'); el.setAttribute('id', id); return el; };
{
  // The sign-in box, as app.js shows it: the title is focused first, then the box renders.
  const title = document.createElement('h1');
  title.setAttribute('id', 'page-title');
  title.focus();
  auth.login(context(null));
  await settle();
  out.signInFocus = focusedId();
}
{
  // Someone who has already moved into another field keeps the cursor there.
  const typed = elementWithId('typed-elsewhere');
  typed.focus();
  auth.login(context(null));
  await settle();
  out.signInFocusKeptWhenTyping = focusedId();
}
{
  document.activeElement = document.body;
  auth.redeem(context(8));
  await settle();
  out.redeemFocus = focusedId();
}
{
  document.activeElement = document.body;
  await admin.account(context(8));
  await settle();
  out.accountFocus = focusedId();
}
{
  const { page, form, before } = await accountPage(1);
  out.accountHintDefault = hintOf(form, 'next');
  fill(form, { current: 'old', next: '', confirm: '' });
  await form.dispatch('submit');
  out.accountEmpty = errorOf(form, 'next');
  out.accountEmptyCalls = calls.length - before;
  fill(form, { current: 'old', next: 'abc', confirm: 'abd' });
  await form.dispatch('submit');
  out.accountMismatch = errorOf(form, 'confirm');
  out.accountMismatchCalls = calls.length - before;
  fill(form, { current: 'old', next: '   ', confirm: '   ' });
  await form.dispatch('submit');
  out.accountWhitespace = errorOf(form, 'next');
  out.accountWhitespaceCalls = calls.length - before;
  fill(form, { current: 'old', next: 'x', confirm: 'x' });
  await submitAccount(form, 'Cancel');
  out.accountOneCharCalls = calls.length - before;
  out.accountOneCharCancel = {
    next: form.querySelector('#next').value,
    statusHidden: form.querySelector('#account-status').hidden,
    status: form.querySelector('#account-status').textContent,
    sameForm: page.querySelector('form') === form,
  };
}
{
  const { form, before } = await accountPage(5);
  out.accountHintFive = hintOf(form, 'next');
  fill(form, { current: 'old', next: 'abcd', confirm: 'abcd' });
  await form.dispatch('submit');
  out.accountFourChars = errorOf(form, 'next');
  out.accountFourCharsCalls = calls.length - before;
  fill(form, { current: 'old', next: 'abcde', confirm: 'abcde' });
  await submitAccount(form, 'Change password');
  out.accountFiveCharsCalls = calls.length - before;
  assert.deepEqual(calls.slice(before), [
    ['change', 'usr_alex', 'old', 'abcde', true],
    ['change', 'usr_alex', 'old', 'abcde'],
  ]);
  out.accountFiveCharsMessage = form.querySelector('#account-status').textContent;
}
{
  const { form, before } = await accountPage(8);
  out.accountHintRaised = hintOf(form, 'next');
  fill(form, { current: 'old', next: 'short', confirm: 'short' });
  await form.dispatch('submit');
  out.accountTooShort = errorOf(form, 'next');
  out.accountTooShortCalls = calls.length - before;
  fill(form, { current: 'old', next: 'longenough', confirm: 'longenough' });
  await submitAccount(form, 'Cancel');
  out.accountAtMinimumCalls = calls.length - before;
}

// -- the reset page: set a new password from the single-use code ----------------
async function redeemPage(minimum) {
  const before = calls.length;
  const ctx = context(minimum);
  const page = auth.redeem(ctx);
  const form = formOf(page);
  return { page, form, before };
}

{
  const { form, before } = await redeemPage(1);
  out.redeemHintDefault = hintOf(form, 'new_password');
  out.redeemAccountLabel = form.querySelector('label[for=account]').textContent;
  out.redeemAccountHint = hintOf(form, 'account');
  fill(form, { account: 'usr_alex', code: 'code', new_password: '', confirm_password: '' });
  await form.dispatch('submit');
  out.redeemEmpty = errorOf(form, 'new_password');
  out.redeemEmptyCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: '   ', confirm_password: '   ' });
  await form.dispatch('submit');
  out.redeemWhitespace = errorOf(form, 'new_password');
  out.redeemWhitespaceCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'abc', confirm_password: 'abd' });
  await form.dispatch('submit');
  out.redeemMismatch = errorOf(form, 'confirm_password');
  out.redeemMismatchCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'x', confirm_password: 'x' });
  await form.dispatch('submit');
  out.redeemOneCharCalls = calls.length - before;
}
{
  const { form, before } = await redeemPage(5);
  out.redeemHintFive = hintOf(form, 'new_password');
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'abcd', confirm_password: 'abcd' });
  await form.dispatch('submit');
  out.redeemFourChars = errorOf(form, 'new_password');
  out.redeemFourCharsCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'abcde', confirm_password: 'abcde' });
  await form.dispatch('submit');
  out.redeemFiveCharsCalls = calls.length - before;
}
{
  const { form, before } = await redeemPage(8);
  out.redeemHintRaised = hintOf(form, 'new_password');
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'short', confirm_password: 'short' });
  await form.dispatch('submit');
  out.redeemTooShort = errorOf(form, 'new_password');
  out.redeemTooShortCalls = calls.length - before;
}
{
  // Signed out: the page has no session answer, so it states no number (5bb.363 item s1).
  const { form, before } = await redeemPage(null);
  out.redeemSignedOutHint = hintOf(form, 'new_password');
  out.redeemSignedOutHintHasNumber = /\d/.test(out.redeemSignedOutHint || '');
  fill(form, { account: 'usr_alex', code: 'code', new_password: '', confirm_password: '' });
  await form.dispatch('submit');
  out.redeemSignedOutEmpty = errorOf(form, 'new_password');
  out.redeemSignedOutEmptyCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: '   ', confirm_password: '   ' });
  await form.dispatch('submit');
  out.redeemSignedOutWhitespace = errorOf(form, 'new_password');
  out.redeemSignedOutWhitespaceCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'abc', confirm_password: 'abd' });
  await form.dispatch('submit');
  out.redeemSignedOutMismatch = errorOf(form, 'confirm_password');
  out.redeemSignedOutMismatchCalls = calls.length - before;
  fill(form, { account: 'usr_alex', code: 'code', new_password: 'x', confirm_password: 'x' });
  await form.dispatch('submit');
  out.redeemSignedOutOneCharCalls = calls.length - before;
}

console.log(JSON.stringify(out).replace(/[^\x00-\x7f]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0')));
