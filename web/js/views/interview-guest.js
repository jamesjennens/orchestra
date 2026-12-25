import { brandMark, h, mount } from '../dom.js';
import { ApiError } from '../api.js';

const PAGE = '/interview';
const LINK_ID = /^il-[0-9a-f]{12}$/;
const TOKEN = /^[A-Za-z0-9_-]{43}$/;
const ENDED = new Set(['interview_closed', 'interview_links_disabled', 'guest_session_expired',
  'guest_session_refused', 'link_ended', 'link_used']);

export function isGuestRoute(route) {
  return route === PAGE || route.startsWith(PAGE + '/');
}

function randomId() {
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function draft(link, action, text) {
  if (!LINK_ID.test(link || '')) return '';
  const key = 'orchestra-interview-draft:' + link;
  try {
    if (action === 'read') return sessionStorage.getItem(key) || '';
    if (action === 'write' && text) sessionStorage.setItem(key, text);
    else sessionStorage.removeItem(key);
  } catch { /* The textarea still works when tab storage is unavailable. */ }
  return '';
}

export async function guestPage(root, route, transport) {
  const resume = route.match(/^\/interview\/session\/(il-[0-9a-f]{12})$/);
  let link = resume ? resume[1] : null;
  let token = route.slice(PAGE.length + 1);
  if (!TOKEN.test(token)) token = null;
  let csrf = null;
  let expectedHash = '#' + route;
  const content = h('section', { class: 'stack' });
  const page = h('main', { class: 'auth' }, h('div', { class: 'auth-card' },
    h('div', { class: 'brand' }, brandMark(), h('span', null, 'Orchestra')), content));
  mount(root, page);
  const current = () => page.parentNode === root && location.hash === expectedHash;

  function replace(path) {
    history.replaceState(null, '', '#' + path);
    expectedHash = '#' + path;
  }

  async function request(method, path, body, value) {
    const headers = { Accept: 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (value) headers['X-CSRF-Token'] = value;
    const response = await transport(method, path, headers, body === undefined ? undefined : JSON.stringify(body));
    if (response.status >= 200 && response.status < 300) return response.data;
    const error = response.data && response.data.error;
    throw new ApiError(response.status, error && error.code,
      error && error.message || 'The interview could not be reached.');
  }

  const endpoint = (action) => `/v1/interview/${link}/${action}`;
  const used = 'This link has already been used. Ask the person who sent it to you for a new one.';
  function failure(error, fromLink = false) {
    if (!current()) return;
    if (ENDED.has(error.code)) {
      csrf = null;
      draft(link, 'clear');
    }
    const message = fromLink && error.code === 'guest_session_refused' ? used : error.message;
    mount(content, h('h1', null, 'Interview'), h('p', { role: 'alert' }, message),
      !ENDED.has(error.code) && link && !token ? h('button', { type: 'button', onclick: () => load() }, 'Try again') : null);
  }

  async function load(fromLink = false) {
    try {
      const data = await request('GET', endpoint('me'));
      if (current()) showSession(data);
    } catch (error) { failure(error, fromLink); }
  }

  function showSession(data) {
    csrf = data.csrf;
    const messages = data.messages || [];
    const answer = h('textarea', { id: 'interview-answer', maxlength: 4000, rows: 5, required: true,
      value: draft(link, 'read'), oninput: () => draft(link, 'write', answer.value) });
    const alert = h('p', { role: 'alert' });
    let working = false;
    let attempt;

    async function send(action, text) {
      if (working) return;
      working = true;
      if (!attempt || attempt.action !== action || attempt.text !== text) attempt = { action, text, id: randomId() };
      const payload = { operation_id: attempt.id };
      if (action === 'answer' || action === 'correct') payload.text = text;
      if (action === 'confirm') payload.summary_sequence = text;
      try {
        const result = await request('POST', endpoint(action), payload, csrf);
        if (!current()) return;
        if (action === 'answer' || action === 'skip' || action === 'forget' || action === 'confirm') draft(link, 'clear');
        if (action === 'correct') correction.value = '';
        if (action === 'confirm') {
          // The link is finished and its cookie ended: the transcript is handed over once (design 2.5).
          csrf = null;
          mount(content, h('h1', null, data.label || 'Interview'),
            h('p', { role: 'status' }, 'Thank you. This interview is finished.'),
            h('h2', null, 'Your copy of the interview'),
            h('pre', { class: 'interview-transcript' }, result.transcript || ''));
          return;
        }
        if (action === 'forget') {
          csrf = null;
          mount(content, h('h1', null, 'Interview'), h('p', { role: 'status' }, 'This browser has forgotten the interview.'));
          return;
        }
        const line = result.line;
        showSession({ ...data, paused: result.paused,
          open_question: action === 'pause' ? data.open_question : null,
          messages: line && !messages.some((item) => item.sequence === line.sequence) ? [...messages, line] : messages });
      } catch (error) {
        if (ENDED.has(error.code)) failure(error);
        else if (current()) alert.textContent = error.message;
        if (error.status && error.status < 500) attempt = null;
      } finally { working = false; }
    }

    const lines = messages.map((line) => h('li', null, h('strong', null, line.author && line.author.name), ' ',
      line.kind === 'pause' ? 'Paused' : line.kind === 'skip' ? 'Skipped the question' : line.text));
    const correction = h('textarea', { id: 'interview-correction', maxlength: 4000, rows: 3 });
    // The end summary, as its text only, with "Confirm" and "Fix something" (design 2.5, step 3c).
    const summary = data.summary ? h('section', { class: 'stack', 'aria-label': 'Summary' },
      h('h2', null, 'Summary'), h('p', null, data.summary.text),
      h('div', { class: 'actions' }, h('button', { type: 'button', class: 'primary', 'data-action': 'interview-confirm',
        onclick: () => send('confirm', data.summary.sequence) }, 'Confirm')),
      h('form', { class: 'stack', onsubmit: (event) => {
        event.preventDefault();
        if (correction.value.trim()) return send('correct', correction.value);
      } }, h('label', { for: 'interview-correction' }, 'Fix something'), correction,
      h('div', { class: 'actions' }, h('button', { type: 'submit' }, 'Send the fix')))) : null;
    document.title = 'Interview · Orchestra';
    mount(content, h('h1', null, data.label || 'Interview'), h('p', null, data.intro),
      data.progress ? h('p', { class: 'small muted' }, data.progress) : null,
      data.paused ? h('p', { role: 'status' }, 'Paused') : null,
      lines.length ? h('ul', { 'aria-label': 'Interview messages' }, lines) : null,
      data.open_question ? h('form', { class: 'stack', onsubmit: (event) => {
        event.preventDefault();
        if (answer.value.trim()) return send('answer', answer.value);
      } }, h('p', null, data.open_question.text), h('label', { for: 'interview-answer' }, 'Your answer'), answer,
      h('div', { class: 'actions' }, h('button', { type: 'submit', class: 'primary' }, 'Send answer'),
        h('button', { type: 'button', onclick: () => send('skip') }, 'Skip question'))) :
        h('p', { role: 'status' }, 'There is no open question.'),
      summary,
      alert,
      h('div', { class: 'actions' }, h('button', { type: 'button', onclick: () => !working && load() }, 'Refresh'),
        h('button', { type: 'button', onclick: () => send('pause'), disabled: data.paused }, 'Pause'),
        h('button', { type: 'button', 'data-action': 'interview-forget', onclick: () => send('forget') }, 'Forget this browser')));
  }

  function showStart(view) {
    const input = view.check_code_needed ? h('input', { id: 'interview-code', maxlength: 6, pattern: '[0-9]{6}',
      inputmode: 'numeric', autocomplete: 'off', required: true }) : null;
    const alert = h('p', { role: 'alert' });
    const button = h('button', { type: 'submit', class: 'primary' }, 'Start the interview');
    let nonce;
    let uncertain = false;
    let retryUsed = false;
    const form = h('form', { class: 'stack', onsubmit: async (event) => {
      event.preventDefault();
      if (!token || button.disabled || (input && !/^[0-9]{6}$/.test(input.value))) return;
      button.disabled = true;
      if (uncertain) retryUsed = true;
      try {
        nonce ||= randomId();
        const body = { token, nonce };
        if (input) body.code = input.value;
        await request('POST', '/v1/interview/bind', body);
        token = null;
        if (input) input.value = '';
        if (current()) await load();
      } catch (error) {
        if (!current()) return;
        if (ENDED.has(error.code)) {
          token = null;
          failure(error);
          return;
        }
        uncertain = uncertain || error.uncertain === true;
        alert.textContent = retryUsed ? 'Open the original link again to check whether the interview started.' : error.message;
        if (uncertain && !retryUsed) button.textContent = 'Retry Start';
      } finally { button.disabled = !token || retryUsed; }
    } }, input ? h('label', { for: 'interview-code' }, 'Six-digit check code') : null, input, alert, button);
    mount(content, h('h1', null, view.label || 'Interview'), view.intro ? h('p', null, view.intro) : null,
      view.inviter ? h('p', null, 'Invited by ', view.inviter) : null,
      view.member_cookie ? h('p', { class: 'banner' }, 'This browser is signed in to Orchestra. ',
        view.label ? `This link is for ${view.label}. ` : '', 'Pressing Start uses up the link.') : null, form);
  }

  if (token) {
    try {
      replace(PAGE);
      const view = await request('POST', '/v1/interview/view', { token });
      if (!current()) return;
      if (!LINK_ID.test(view.link)) throw new Error('The server returned an invalid interview link.');
      link = view.link;
      replace(PAGE + '/session/' + link);
      if (view.state === 'bound') {
        token = null;
        await load(true);
      } else showStart(view);
    } catch (error) {
      token = null;
      failure(error);
    }
  } else if (link) await load();
  else mount(content, h('h1', null, 'Interview'), h('p', null, 'Open the link you were sent to start the interview.'));
}
