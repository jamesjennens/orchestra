import { h, time } from '../dom.js';
import { describe } from '../ui.js';

// The old words of a decision, and who asked for a change of them (kittrial-ebjl): two lists, and no claim that one
// explains the other. A version names no author. Every text goes into the page as text, never as markup.
const FIELDS = [['title', 'Title'], ['description', 'Description'], ['acceptance_criteria', 'Acceptance']];

// The type as the tracker takes it (dec and adr mean decision, in any case), or the label.
export function isDecision(task) {
  const type = String((task && task.issue_type) || '');
  if (type === 'event' || type === 'gate') return false;
  return type === 'decision' || ['dec', 'adr'].includes(type.toLowerCase())
    || Boolean(task && Array.isArray(task.labels) && task.labels.includes('decision'));
}

const digest = (label, value) => h('div', null, `${label}: `, h('code', null, value));

function versionItem(version) {
  return h('li', { 'data-version': version.at }, h('p', { class: 'small muted' }, time(version.at), ' ', version.at),
    FIELDS.map(([key, label]) => version[key]
      ? h('div', null, h('p', { class: 'small muted' }, label), h('pre', { class: 'small' }, version[key])) : null),
    h('details', null, h('summary', { class: 'small' }, 'Digests (SHA-256)'),
      h('div', { class: 'small' }, FIELDS.map(([key, label]) => digest(label, version.sha256[key])))));
}

function requestItem(request) {
  const changed = FIELDS.filter(([key]) => request.fields[key].before !== request.fields[key].after);
  return h('li', { 'data-request': request.comment_id },
    h('p', { class: 'small' }, `${request.asked_by_name || request.asked_by || 'Unknown'} asked `, time(request.asked_at),
      ` to change: ${changed.map(([, label]) => label.toLowerCase()).join(', ') || 'nothing'}`),
    h('details', null, h('summary', { class: 'small' }, 'Digests (SHA-256)'),
      h('div', { class: 'small' }, changed.map(([key, label]) => [
        digest(`${label} before`, request.fields[key].before), digest(`${label} after`, request.fields[key].after)]))));
}

export function decisionTextLists(read) {
  return h('div', { class: 'stack' },
    h('h3', { class: 'small' }, 'Versions'), h('p', { class: 'small muted' }, read.versions_heading),
    h('ol', { class: 'stack' }, read.versions.map(versionItem)),
    read.versions_note ? h('p', { class: 'small', 'data-versions-note': '' }, read.versions_note) : null,
    h('h3', { class: 'small' }, 'Requests for a change'), h('p', { class: 'small muted' }, read.requests_heading),
    read.requests.length ? h('ol', { class: 'stack' }, read.requests.map(requestItem)) : h('p', { class: 'small muted' }, 'None.'),
    read.requests_note ? h('p', { class: 'small', 'data-requests-note': '' }, read.requests_note) : null);
}

// Closed at first; the lists are read when it is opened, and again after a read that failed.
export function decisionTextFold(load) {
  const body = h('div', { class: 'fold-body' });
  const fold = h('details', { class: 'fold', 'data-decision-text': '' }, h('summary', null, 'Earlier texts of this decision'), body);
  let state = 'unread';
  fold.addEventListener('toggle', async () => {
    if (!fold.open || state !== 'unread') return;
    state = 'reading';
    body.replaceChildren(h('p', { class: 'small muted' }, 'Reading…'));
    try {
      body.replaceChildren(decisionTextLists(await load()));
      state = 'read';
    } catch (error) {
      body.replaceChildren(h('p', { class: 'small', role: 'alert' }, describe(error)));
      state = 'unread';
    }
  });
  return fold;
}
