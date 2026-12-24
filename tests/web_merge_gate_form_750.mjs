// kittrial-5bb.750 slice 2d (D05): the Take slot form's head field on the real merge-slot page, with a
// fake API, and api.js's acquireMergeSlot body through a fake transport.
const [shimUrl, viewUrl, apiUrl] = process.argv.slice(2);
await import(shimUrl);
const { mergeSlotPanel } = await import(viewUrl);
const { createApi } = await import(apiUrl);
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const find = (panel, tag, label) => Array.from(panel.querySelectorAll(tag))
  .find((node) => node.getAttribute && node.getAttribute('aria-label') === label);
async function form(requiresHead, headValue) {
  const sent = [];
  const panel = mergeSlotPanel({ api: {
    mergeSlot: async () => ({ available: true, holder: null, current_actor: 'usr_x', can_coordinate: true,
                              premerge_requires_head: requiresHead }),
    acquireMergeSlot: async (...args) => { sent.push(args); return {}; },
  } }, { id: 'pp', role: 'owner' });
  document.body.append(panel); await settle(); await settle();
  const head = find(panel, 'input', 'Head commit (full hash)');
  find(panel, 'input', 'Task id').value = 'pp-task';
  find(panel, 'input', 'Integration target').value = 'main';
  head.value = headValue;
  const take = Array.from(panel.querySelectorAll('button')).find((node) => node.textContent === 'Take slot');
  await take.dispatch('click'); await settle();
  return { required: head.getAttribute('required') !== null, sent: sent.map((args) => args.length > 3 ? args[3] : null) };
}
const on = await form(true, 'A'.repeat(40));
const offEmpty = await form(false, '');
const offBlank = await form(false, '   ');
const bodies = [];
const api = createApi(async (method, path, headers, body) => { bodies.push(JSON.parse(body)); return { status: 200, data: {} }; });
await api.acquireMergeSlot('pp', 'pp-task', 'main', 'a'.repeat(40));
await api.acquireMergeSlot('pp', 'pp-task', 'main', undefined);
await api.acquireMergeSlot('pp', 'pp-task', 'main', '');
console.log(JSON.stringify({ onRequired: on.required, offRequired: offEmpty.required, onSent: on.sent,
  offSent: offEmpty.sent, blankSent: offBlank.sent, bodies }));
