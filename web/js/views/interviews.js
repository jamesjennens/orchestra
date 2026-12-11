import { h, mount, confirmDialog, time } from '../dom.js';
import { describe } from '../ui.js';

const listPath = (pid) => `/p/${encodeURIComponent(pid)}/interviews`;
const interviewPath = (pid, iid) => `${listPath(pid)}/${encodeURIComponent(iid)}`;

export function notices(ctx, items, linkToInterview = false) {
  if (!items || !items.length) return null;
  return h('section', { class: 'panel stack', 'aria-label': 'Interview notices' },
    items.map((item) => h('p', null, item.message, linkToInterview ? h('a', {
      href: ctx.href(interviewPath(item.project, item.interview_id)),
    }, ' Open interview') : null)));
}

function linkOnce(result, label) {
  if (!result.token_available) return h('p', { role: 'status' }, result.note);
  const url = result.url || new URL(result.path, location.origin).href;
  const link = h('input', { id: 'new-interview-link', type: 'text', readonly: true, value: url });
  const status = h('p', { role: 'status' });
  return h('section', { class: 'panel stack' },
    h('h2', null, 'Link for ', label), h('p', null, result.note),
    h('p', null, 'Don’t open this link yourself. Pressing Start uses it up.'),
    h('label', { for: 'new-interview-link' }, 'Interview link'), link,
    h('button', { type: 'button', onclick: async () => {
      try { await navigator.clipboard.writeText(url); status.textContent = 'Link copied.'; }
      catch { link.select(); status.textContent = 'Copy the selected link.'; }
    } }, 'Copy link'), status,
    result.check_code ? h('p', null, 'Check code ', h('strong', null, result.check_code),
      '. Give the code to the guest separately from the link.') : null);
}

function submission(host, run, show) {
  const alert = h('p', { role: 'alert' });
  host.appendChild(alert);
  let pending = false;
  return async (event) => {
    if (event) event.preventDefault();
    if (pending) return;
    pending = true;
    alert.textContent = '';
    try { await show(await run()); }
    catch (error) { alert.textContent = describe(error); }
    finally { pending = false; }
  };
}

export async function list(ctx, { pid }) {
  const data = await ctx.api.interviews(pid);
  const actions = h('div', { class: 'stack' });
  const rows = h('ul', { class: 'list' });
  const all = [...data.items];
  const project = ctx.projects.find((item) => item.id === pid) || {};

  function drawRows() {
    mount(rows, all.length ? all.map((interview) => {
      const latest = (interview.links || [])[0];
      return h('li', null, h('a', { href: ctx.href(interviewPath(pid, interview.id)) }, interview.label),
        ' ', h('span', { class: 'small muted' }, interview.state === 'closed' ? 'Closed' : latest && latest.state),
        ' ', time(interview.created_at));
    }) : h('li', null, 'No interviews yet.'));
  }

  drawRows();
  if (data.enabled && data.may_invite && !project.archived) {
    const label = h('input', { id: 'interview-label', maxlength: 60, required: true });
    const intro = h('textarea', { id: 'interview-intro', rows: 3, maxlength: 600, required: true });
    const inPerson = h('input', { type: 'checkbox', checked: !data.check_code_default });
    const ttl = h('input', { id: 'interview-ttl', type: 'number', min: data.min_ttl_hours,
      max: data.max_ttl_hours, value: data.default_ttl_hours, required: true });
    const form = h('form', { class: 'panel stack' }, h('h2', null, 'Make an interview link'),
      h('label', { for: 'interview-label' }, 'Guest label'), label,
      h('label', { for: 'interview-intro' }, 'Introduction'), intro,
      h('label', { for: 'interview-ttl' }, 'Link expires after (hours)'), ttl,
      h('label', null, inPerson, ' I’m handing this link over in person'),
      h('button', { type: 'submit', class: 'primary' }, 'Make link'));
    form.addEventListener('submit', submission(form, () => ctx.api.createInterview(pid, {
      label: label.value, intro: intro.value, check_code: !inPerson.checked, ttl_hours: Number(ttl.value),
    }), (created) => {
      if (!all.some((item) => item.id === created.interview.id)) all.unshift(created.interview);
      drawRows();
      mount(actions, linkOnce(created, created.interview.label));
    }));
    actions.appendChild(form);
  }

  return h('div', { class: 'stack' }, h('h1', { tabindex: '-1' }, 'Interviews'),
    data.off_sentence ? h('p', { class: 'banner' }, data.off_sentence) : null,
    data.not_ready_sentence ? h('p', { class: 'banner' }, data.not_ready_sentence) : null,
    actions, rows);
}

export async function detail(ctx, { pid, iid }) {
  const host = h('div', { class: 'stack' });
  let issued = null;

  async function draw(data) {
    const view = data.interview;
    const newest = (view.links || [])[0];
    const inviter = newest && ctx.me && newest.inviter === ctx.me.id;
    const actions = h('div', { class: 'actions' });
    const question = data.open_question;
    const project = ctx.projects.find((item) => item.id === pid) || {};
    const mayWrite = data.enabled && data.may_invite && !project.archived;
    const finished = newest && newest.state === 'finished';

    function action(name, label, confirmation) {
      const key = name === 'start-again' || !newest ? {} : { link_id: newest.id };
      const invoke = submission(actions, async () => {
        if (confirmation && !await confirmDialog({ title: label, body: confirmation, confirmLabel: label, danger: true })) return null;
        return ctx.api.interviewAction(pid, iid, name, key);
      }, (result) => {
        if (!result) return;
        if (result.interview) issued = linkOnce(result, result.interview.label);
        if (name === 'start-again' && result.interview) {
          mount(actions, issued, h('a', { href: ctx.href(interviewPath(pid, result.interview.id)) }, 'Open new interview'));
        } else return refresh(actions);
      });
      actions.appendChild(h('button', { type: 'button', onclick: invoke }, label));
    }

    if (newest && ['bound', 'finished'].includes(newest.state) && mayWrite && inviter && !newest.binding_confirmed_at) {
      action('confirm-binding', 'That was them');
    }
    if (!finished && view.state === 'closed') {
      if (mayWrite) action('start-again', 'Start again for ' + view.label);
    } else if (!finished) {
      if (newest && ['pending', 'bound'].includes(newest.state) && (inviter || data.may_invite)) {
        action('revoke', 'Revoke link', 'This ends the link and any guest session it holds.');
        if (newest.state === 'bound') {
          action('not-them', 'Not them: revoke', 'This closes the interview for good.');
        }
      }
      if (mayWrite) action('reissue', 'Re-issue link');
    }

    let form = null;
    if (mayWrite && !finished && view.state === 'open' && !question) {
      const input = h('textarea', { id: 'member-interview-question', rows: 3, maxlength: 600, required: true });
      form = h('form', { class: 'panel stack' }, h('label', { for: 'member-interview-question' }, 'Question'), input,
        h('button', { type: 'submit', class: 'primary' }, 'Ask question'));
      form.addEventListener('submit', submission(form,
        () => ctx.api.interviewAction(pid, iid, 'posts', { kind: 'question', text: input.value }), () => refresh(form)));
    }
    const lines = data.lines || [];
    const last = lines.length ? lines[lines.length - 1].sequence : 0;
    const more = last < data.last_sequence ? h('button', { type: 'button', onclick: async () => {
      const next = await ctx.api.interview(pid, iid, { since: last });
      if (host.isConnected) draw({ ...next, lines: [...lines, ...next.lines] });
    } }, 'More messages') : null;
    mount(host, h('a', { href: ctx.href(listPath(pid)) }, 'Interviews'),
      h('h1', { tabindex: '-1' }, view.label), h('p', null, view.intro),
      notices(ctx, data.notices), issued, actions, form,
      question ? h('p', { role: 'status' }, 'Waiting for an answer') : null,
      lines.length ? h('ol', { 'aria-label': 'Interview messages' }, lines.map((line) => h('li', null,
        h('strong', null, line.author.name), ' ', line.kind === 'pause' ? 'Paused' : line.kind === 'skip' ? 'Skipped' : line.text))) : null,
      more,
      h('button', { type: 'button', onclick: () => refresh(host) }, 'Refresh'));
  }

  async function refresh(target) {
    try { await draw(await ctx.api.interview(pid, iid)); }
    catch (error) { target.appendChild(h('p', { role: 'alert' }, describe(error))); }
  }

  await draw(await ctx.api.interview(pid, iid));
  return host;
}
