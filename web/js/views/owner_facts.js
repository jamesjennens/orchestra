import { h } from '../dom.js';
import { describe } from '../ui.js';
import { ownerNav } from './owner_todos.js';

function route(base, filters) {
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value)).toString();
  return base + (query ? '?' + query : '');
}

function statement(ctx, row) {
  const routes = (row.links || []).map(({ project_id, task_id }) => h('li', null,
    h('a', { href: ctx.href(`/p/${encodeURIComponent(project_id)}/t/${encodeURIComponent(task_id)}`) }, task_id)));
  return h('li', { class: 'card stack', style: 'overflow-wrap: anywhere' },
    h('div', { class: 'muted' }, h('time', { datetime: row.stated_on }, row.stated_on),
      ' · ', row.type === 'decision' ? 'Decision' : 'Fact', ' · ', row.status,
      row.subject_name ? h('span', null, ' · ', h('bdi', null, row.subject_name)) : null),
    h('p', null, row.statement ?? 'Statement withdrawn'),
    h('div', { class: 'muted' }, 'Recorded by ', h('bdi', null, row.recorded_by.name)),
    routes.length ? h('ul', { 'aria-label': 'Routed to tasks' }, routes) : null);
}

export async function page(ctx, { pid } = {}) {
  const base = pid ? `/p/${pid}/ownerfacts` : '/owner';
  const modes = pid ? ['current', 'history'] : ['current', 'history', 'draft'];
  const labels = { current: 'Current', history: 'History', draft: 'Drafts' };
  const requested = ctx.query?.get('status');
  const status = modes.includes(requested) ? requested : 'current';
  const q = ctx.query?.get('q') || '';
  const cursor = ctx.query?.get('cursor') || '';
  const filters = { status, q, cursor };
  const search = h('input', { id: 'owner-facts-query', type: 'search', maxLength: 80, value: q });
  const searchForm = h('form', { class: 'stack', onsubmit: (event) => {
    event.preventDefault();
    ctx.go(route(base, { status, q: search.value.trim() }));
  } }, h('label', { for: 'owner-facts-query' }, 'Search facts and decisions'),
  h('div', { class: 'row' }, search, h('button', { type: 'submit' }, 'Search')));
  const tabs = h('nav', { class: 'row', 'aria-label': 'Facts and decisions views' }, modes.map((mode) =>
    h('a', { class: 'btn', 'aria-current': mode === status ? 'page' : null,
      href: ctx.href(route(base, { status: mode, q })) }, labels[mode])));
  const body = h('section', { class: 'stack', 'aria-labelledby': 'owner-facts-title' },
    h('h1', { id: 'owner-facts-title' }, 'Facts and decisions'), pid ? null : ownerNav(ctx, 'facts'), tabs, searchForm);
  try {
    const result = await ctx.api.ownerFacts(pid, Object.fromEntries(Object.entries(filters).filter(([, value]) => value)));
    if (result.items.length) {
      body.append(h('ul', { class: 'stack', style: 'list-style: none; padding: 0' },
        result.items.map((row) => statement(ctx, row))));
    } else {
      body.append(h('p', { role: 'status', class: 'muted' }, 'No facts or decisions in this view.'));
    }
    if (result.next_cursor) {
      body.append(h('a', { class: 'btn', href: ctx.href(route(base, { status, q, cursor: result.next_cursor })) }, 'Next page'));
    }
  } catch (error) {
    body.append(h('p', { role: 'status', class: 'banner' }, describe(error)));
    if (cursor) body.append(h('a', { href: ctx.href(route(base, { status, q })) }, 'Start at the first page'));
  }
  return body;
}
