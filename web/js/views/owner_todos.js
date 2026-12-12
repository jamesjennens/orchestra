import { h } from '../dom.js';
import { describe, errorState } from '../ui.js';

const horizons = [['now', 'Now'], ['next-office-visit', 'Next office visit'], ['no-rush', 'No rush']];
const base = '/owner/todos';

export function ownerNav(ctx, current) {
  return h('nav', { class: 'row', 'aria-label': 'Owner work' },
    h('a', { href: ctx.href(base), 'aria-current': current === 'todos' ? 'page' : null }, 'Tasks for you'),
    h('a', { href: ctx.href('/owner'), 'aria-current': current === 'facts' ? 'page' : null }, 'Your facts and decisions'));
}

function oneLine(ctx, row, action) {
  const isAnswer = action === 'answer';
  const input = h('input', { id: row.id + '-' + action, type: 'text', maxLength: isAnswer ? 240 : 320,
    required: true, style: 'width:100%; min-width:0' });
  const type = h('select', { 'aria-label': 'Statement type' },
    h('option', { value: 'decision' }, 'Decision'), h('option', { value: 'fact' }, 'Fact'));
  const submit = h('button', { type: 'submit', class: 'primary' }, isAnswer ? 'Send answer' : 'Create private draft');
  const status = h('p', { role: 'status' });
  return h('form', { class: 'stack', onsubmit: async (event) => {
    event.preventDefault();
    const value = input.value.trim();
    if (!value) return;
    submit.disabled = true;
    try {
      const body = isAnswer ? { answer: value } : { type: type.value, statement: value };
      await ctx.api.changeOwnerTodo(row.project, row.id, action, { ...body, expected_revision: row.revision });
      input.disabled = true;
      type.disabled = true;
      status.textContent = isAnswer ? 'Answer saved in Archive.' : 'Draft saved in Your facts and decisions.';
    } catch (error) {
      status.textContent = describe(error);
      submit.disabled = false;
    }
  } }, h('label', { for: row.id + '-' + action }, isAnswer ? 'One-line answer' : 'Condensed statement'),
  input, isAnswer ? null : type, submit, status);
}

function item(ctx, row) {
  const canPromote = row.answer && !row.statement_id;
  return h('li', { class: 'card stack', style: 'overflow-wrap:anywhere' },
    h('h3', { class: 'small' }, row.title),
    h('p', { class: 'muted' }, row.project, ' · Raised by ', h('bdi', null, row.raiser.name)),
    h('p', null, row.reason),
    row.default_text ? h('p', null, 'Suggested default · ', row.default_text) : null,
    row.due_at ? h('p', { class: row.overdue ? 'banner' : 'muted' },
      row.overdue ? 'Overdue · ' : 'Due · ', h('time', { datetime: row.due_at }, new Date(row.due_at).toLocaleString())) : null,
    row.answer ? h('p', null, row.answer) : null,
    row.delivery ? h('p', { class: 'muted' }, { unread: 'Reply delivered', seen: 'Reply seen',
      pending: 'Reply awaiting reassignment' }[row.delivery]) : null,
    (row.links || []).map(({ project_id, task_id }) => h('a', {
      href: ctx.href(`/p/${encodeURIComponent(project_id)}/t/${encodeURIComponent(task_id)}`)
    }, task_id)),
    row.status === 'open' ? oneLine(ctx, row, 'answer') : null,
    canPromote ? h('details', null, h('summary', null, 'Promote answer'), oneLine(ctx, row, 'promote')) : null);
}

export function ownerReplyItems(ctx, notes, refresh) {
  return notes.length ? h('ul', { class: 'stack' }, notes.map((note) => {
    const status = h('p', { role: 'status' });
    const seen = h('button', { type: 'button', onclick: async () => {
      seen.disabled = true;
      try {
        await ctx.api.seeOwnerReply(note.project, note.id);
        await refresh();
      } catch (error) {
        status.textContent = describe(error);
        seen.disabled = false;
      }
    } }, 'Mark seen');
    return h('li', { class: 'card stack', style: 'overflow-wrap:anywhere' },
      h('h3', { class: 'small' }, note.project), h('p', null, note.body), seen, status);
  })) : null;
}

export async function page(ctx) {
  const requested = ctx.query?.get('status');
  const view = ['archive', 'replies'].includes(requested) ? requested : 'open';
  const cursor = ctx.query?.get('cursor');
  const heading = h('h1', null, 'Tasks for you');
  const nav = h('nav', { class: 'row', 'aria-label': 'To-do views' },
    [['open', 'Open'], ['archive', 'Archive'], ['replies', 'Addressed replies']].map(([name, label]) =>
      h('a', { class: 'btn', href: ctx.href(base + '?status=' + name),
        'aria-current': view === name ? 'page' : null }, label)));
  const root = h('section', { class: 'stack' }, heading, ownerNav(ctx, 'todos'), nav);
  const content = h('div', { class: 'stack' });
  root.append(content);
  async function draw() {
    try {
      if (view === 'replies') {
        const result = await ctx.api.myNotes();
        content.replaceChildren(ownerReplyItems(ctx, result.owner_replies || [], draw)
          || h('p', { role: 'status', class: 'muted' }, 'No unread addressed replies.'));
        return;
      }
      const result = await ctx.api.ownerTodos(cursor ? { status: view, cursor } : { status: view });
      const groups = horizons.flatMap(([key, name]) => {
        const rows = result.items.filter((row) => row.horizon === key);
        return rows.length ? [h('section', { class: 'stack' }, h('h2', null, name),
          h('ul', { class: 'stack', style: 'list-style:none; padding:0' }, rows.map((row) => item(ctx, row))))] : [];
      });
      content.replaceChildren(...(groups.length ? groups :
        [h('p', { role: 'status', class: 'muted' }, view === 'open' ? 'No open owner to-dos.' : 'No archived owner to-dos.')]));
      if (result.next_cursor) {
        const params = new URLSearchParams({ status: view, cursor: result.next_cursor });
        content.append(h('a', { class: 'btn', href: ctx.href(base + '?' + params) }, 'Next page'));
      }
    } catch (error) {
      content.replaceChildren(errorState(error, draw));
      if (cursor) content.append(h('a', { href: ctx.href(base + '?status=' + view) }, 'Start at the first page'));
    }
  }
  await draw();
  return root;
}
